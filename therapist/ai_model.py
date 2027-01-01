import hashlib
import logging
import os
import threading
import time

import requests
from django.core.cache import cache
from django.db import connections, transaction
from django.utils import timezone

from accounts.models import User

from .crisis import contains_crisis_language
from .crisis_ar import contains_crisis_language_ar
from .groq_budget_guard import (
    SOURCE_CHAT,
    check_and_reserve_budget,
    check_and_reserve_budget_with_retry,
    estimate_tokens,
    record_usage,
)
from .luna_prompts import LunaPromptProvider
from .models import JournalEntry

logger = logging.getLogger(__name__)

WEEKLY_LETTER_CACHE_TIMEOUT = 60 * 60 * 24  # 24 hours
WEEKLY_LETTER_MAX_TOKENS = 700
HISTORY_WINDOW = 8
SESSION_END_TAG = "[SESSION_END]"
MEMORY_SUMMARY_MAX_TOKENS = 220
MEMORY_SUMMARY_MAX_CHARS = 600

GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = "openai/gpt-oss-20b"
GROQ_CONNECT_TIMEOUT = 5
GROQ_READ_TIMEOUT = 15
# Budget wait, attempts and backoff together, under gunicorn's 30s timeout.
GROQ_DEADLINE_SECONDS = 25
GROQ_MIN_ATTEMPT_SECONDS = 4  # don't start a retry with less time than this
GROQ_MAX_ATTEMPTS = 2
GROQ_RETRY_BACKOFF_SECONDS = 1


class LunaUnavailable(Exception):
    """Raised when Luna can't reply right now (Groq budget near the ceiling).
    The caller shows an honest fallback line and saves nothing."""


def _used_tokens(data):
    """Tokens Groq counted against the limits, or None if not reported.
    Cached prompt tokens don't count."""
    usage = data.get("usage") or {}
    total = usage.get("total_tokens")
    if total is None:
        return None
    return total - ((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)


def _is_rate_limited(exc):
    return getattr(getattr(exc, "response", None), "status_code", None) == 429


def _call_groq(payload, source=SOURCE_CHAT):
    """Sends a chat completion to Groq. Every attempt reserves its own budget;
    raises LunaUnavailable if there's no room for the first one."""
    deadline = time.monotonic() + GROQ_DEADLINE_SECONDS
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }

    prompt_tokens = sum(estimate_tokens(m["content"]) for m in payload["messages"])
    response_tokens = payload["max_tokens"]
    reservation = check_and_reserve_budget_with_retry(
        prompt_tokens, estimated_response_tokens=response_tokens, source=source
    )
    if not reservation:
        raise LunaUnavailable("Groq budget unavailable")

    last_error = None
    for attempt in range(GROQ_MAX_ATTEMPTS):
        if attempt:
            time.sleep(GROQ_RETRY_BACKOFF_SECONDS)
            if deadline - time.monotonic() < GROQ_MIN_ATTEMPT_SECONDS:
                break
            reservation = check_and_reserve_budget(prompt_tokens, response_tokens, source)
            if not reservation:
                break

        remaining = deadline - time.monotonic()
        connect = min(GROQ_CONNECT_TIMEOUT, remaining / 2)
        timeout = (connect, min(GROQ_READ_TIMEOUT, remaining - connect))
        try:
            response = requests.post(GROQ_URL, json=payload, headers=headers, timeout=timeout)
            response.raise_for_status()
            data = response.json()
            used = _used_tokens(data)
            if used is not None:
                record_usage(reservation, used)
            content = data["choices"][0]["message"]["content"]
            if not content or not content.strip():
                # openai/gpt-oss models spend part of max_tokens on internal
                # reasoning before the answer; with a tight budget and a long
                # history, reasoning can consume the whole budget and leave
                # content empty. Treat that as a failure so the caller falls
                # back instead of saving a blank ai_response.
                raise ValueError("Groq returned empty content")
            return content
        except (requests.RequestException, KeyError, IndexError, ValueError) as exc:
            if _is_rate_limited(exc):
                raise  # retrying a 429 only burns more of the limit
            last_error = exc

    raise last_error


def generate_ai_response(
    emoji, thoughts, history=None, preferred_language=None, gender=None,
    memory_summary=None, context_flag=None
):
    if contains_crisis_language(thoughts):
        # Currently unreachable: views.py already runs its own (bilingual)
        # crisis check and returns before ever calling this function. Kept
        # correct defensively — localized/gendered like views.py's crisis
        # path, in case a future caller reaches generate_ai_response()
        # without doing its own crisis check first.
        return LunaPromptProvider.get_crisis_response(preferred_language, gender)

    history = (history or [])[-HISTORY_WINDOW:]
    system_prompt = LunaPromptProvider.get_system_prompt(
        preferred_language, gender, memory_summary, context_flag
    )

    payload = {
        "model": GROQ_MODEL,
        "temperature": 0.85,  # more natural, less robotic
        "max_tokens": 400,  # gpt-oss spends part of this on reasoning before
        # it writes the reply; 180 let long-history turns get fully consumed
        # by reasoning, leaving an empty response (see _call_groq above)
        "reasoning_effort": "low",  # keep reasoning short so it doesn't eat the reply budget
        "top_p": 0.9,  # more varied word choices
        "frequency_penalty": 0.6,  # prevents Luna repeating herself
        "presence_penalty": 0.5,  # encourages fresh responses each turn
        "messages": [
            {
                "role": "system",
                "content": system_prompt,
            },
            *history,
            {
                "role": "user",
                "content": f"Emoji: {emoji}\nThoughts: {thoughts}",
            },
        ],
    }
    return _call_groq(payload)


def _redact_crisis(text):
    if contains_crisis_language(text) or contains_crisis_language_ar(text):
        return "(a difficult moment)"
    return text


def _build_session_transcript(history, emoji, thoughts, ai_reply):
    transcript = []
    for msg in history or []:
        content = msg.get("content", "")
        if msg.get("role") == "user":
            content = _redact_crisis(content)
        transcript.append({"role": msg.get("role"), "content": content})
    transcript.append({
        "role": "user",
        "content": f"Emoji: {emoji}\nThoughts: {_redact_crisis(thoughts)}",
    })
    transcript.append({
        "role": "assistant",
        "content": ai_reply.replace(SESSION_END_TAG, "").strip(),
    })
    return transcript


def _generate_session_memory_summary(transcript, preferred_language, gender, previous_summary=None):
    system_prompt = LunaPromptProvider.get_memory_summary_prompt(
        preferred_language, gender, previous_summary
    )
    transcript_text = "\n".join(f"{m['role']}: {m['content']}" for m in transcript)

    payload = {
        "model": GROQ_MODEL,
        "temperature": 0.7,
        "max_tokens": MEMORY_SUMMARY_MAX_TOKENS,
        "reasoning_effort": "low",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": transcript_text},
        ],
    }
    try:
        return _call_groq(payload)
    except LunaUnavailable:
        return None


def _truncate_summary(summary):
    """Hard cap in case the model ignores the length instruction: cut at the
    last sentence end that fits, else at the last space."""
    if len(summary) <= MEMORY_SUMMARY_MAX_CHARS:
        return summary
    cut = summary[:MEMORY_SUMMARY_MAX_CHARS]
    sentence_end = max(cut.rfind(p) for p in (".", "!", "?", "؟"))
    if sentence_end > 0:
        return cut[: sentence_end + 1]
    return cut.rsplit(" ", 1)[0]


def _session_entry_exists(user_id, entry_id):
    return JournalEntry.objects.filter(pk=entry_id, user_id=str(user_id)).exists()


def _update_user_memory(
    user_id, history, emoji, thoughts, ai_reply, preferred_language, gender, entry_id
):
    try:
        # Delete-all may land before or during this (slow) thread. entry_id is
        # the session's last entry: if it's gone, the session was deleted and
        # must not be folded back into memory.
        if not _session_entry_exists(user_id, entry_id):
            return
        transcript = _build_session_transcript(history, emoji, thoughts, ai_reply)
        # Read fresh from the DB (not the request's user object) so the
        # newest stored note is the one that gets built on. memory_updated_at
        # is read with it so the write below can tell if memory changed
        # (e.g. was reset by delete-all) while Groq was running.
        row = (
            User.objects.filter(id=user_id)
            .values_list("memory_summary", "memory_updated_at")
            .first()
        )
        if row is None:
            return
        previous_summary, previous_updated_at = row
        summary = _generate_session_memory_summary(
            transcript, preferred_language, gender, previous_summary
        )
        if not summary or not summary.strip():
            return
        # Groq stays outside the lock; only the check-and-write is locked, so
        # a delete-all in progress commits first and its reset is seen here.
        with transaction.atomic():
            user = User.objects.select_for_update().filter(id=user_id).first()
            if user is None:
                logger.info("Skipping memory update: user_id=%s no longer exists", user_id)
                return
            if user.memory_updated_at != previous_updated_at:
                logger.info(
                    "Skipping memory update: memory changed meanwhile for user_id=%s", user_id
                )
                return
            if not _session_entry_exists(user_id, entry_id):
                logger.info(
                    "Skipping memory update: session entries deleted for user_id=%s", user_id
                )
                return
            User.objects.filter(id=user_id).update(
                memory_summary=_truncate_summary(summary.strip()),
                memory_updated_at=timezone.now(),
            )
    except Exception:
        logger.exception("Failed to update memory summary for user_id=%s", user_id)
    finally:
        connections.close_all()


def trigger_memory_update(
    user_id, history, emoji, thoughts, ai_reply, preferred_language, gender, entry_id
):
    """Fire-and-forget: summarizes a just-ended session, folding it into the
    user's previously stored memory, on a background thread, so it never delays the
    HTTP response already sent back to the user. entry_id is the session's last
    JournalEntry; the write is skipped if it was deleted in the meantime."""
    threading.Thread(
        target=_update_user_memory,
        args=(user_id, history, emoji, thoughts, ai_reply, preferred_language, gender, entry_id),
        daemon=True,
    ).start()


def _weekly_letter_cache_key(formatted_entries, entries_count, dominant_emoji, preferred_language, gender):
    # preferred_language/gender are part of the key because they change the
    # rendered prompt — without this, a cached English letter could be
    # served to a user who prefers Arabic (or vice versa).
    raw = f"{formatted_entries}|{entries_count}|{dominant_emoji}|{preferred_language}|{gender}".encode()
    return "groq:weekly_letter:" + hashlib.sha256(raw).hexdigest()


def generate_weekly_letter(
    formatted_entries, entries_count, dominant_emoji, preferred_language=None, gender=None,
    source=SOURCE_CHAT,
):
    cache_key = _weekly_letter_cache_key(
        formatted_entries, entries_count, dominant_emoji, preferred_language, gender
    )
    cached_letter = cache.get(cache_key)
    if cached_letter is not None:
        return cached_letter

    system_prompt = LunaPromptProvider.get_weekly_letter_prompt(preferred_language, gender)
    payload = {
        "model": GROQ_MODEL,
        "max_tokens": WEEKLY_LETTER_MAX_TOKENS,
        "reasoning_effort": "low",  # default effort could use up the cap
        "messages": [
            {
                "role": "system",
                "content": system_prompt,
            },
            {
                "role": "user",
                "content": f"Entries:\n{formatted_entries}\nCount: {entries_count}\nDominant: {dominant_emoji}",
            },
        ],
    }
    letter = _call_groq(payload, source=source)
    cache.set(cache_key, letter, timeout=WEEKLY_LETTER_CACHE_TIMEOUT)
    return letter
