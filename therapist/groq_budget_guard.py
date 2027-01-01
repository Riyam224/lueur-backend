"""
groq_budget_guard.py

Keeps Lueur inside Groq's Free tier limits for openai/gpt-oss-20b
(10 requests/min, 100 requests/day, 8,000 tokens/min, 200,000 tokens/day)
without needing Redis or Celery.

One ledger in Django's cache holds every request of the last 24 hours, so all
limits are rolling windows rather than calendar buckets. One request is
reserved per attempt sent to Groq (retries included), and the estimated
tokens are replaced with the real figure once the response reports usage.

The ledger is read and written without a lock, so two processes reserving in
the same instant can record only one of the two. The margins below Groq's
limits are there to absorb that.
"""

import random
import time
import uuid

from django.core.cache import cache

# ---- Our ceilings, with margin below Groq's Free tier limits ----
SAFE_REQUESTS_PER_MINUTE = 8      # Groq: 10
SAFE_REQUESTS_PER_DAY = 90        # Groq: 100
SAFE_TOKENS_PER_MINUTE = 6_400    # Groq: 8,000
SAFE_TOKENS_PER_DAY = 180_000     # Groq: 200,000
SAFE_CRON_REQUESTS_PER_DAY = 30   # the nightly job's share of the 90

SOURCE_CHAT = "chat"  # anything a user is waiting on
SOURCE_CRON = "cron"
# Shorter than a day on purpose: over a full 24h, last night's requests would
# still be counted when tonight's run starts at the same time.
CRON_WINDOW_SECONDS = 23 * 60 * 60

MINUTE_SECONDS = 60
DAY_SECONDS = 24 * 60 * 60
LEDGER_KEY = "groq:ledger"

# Longest a request waits for room in the per-minute window. Kept small so
# that the wait plus the Groq attempts finish inside gunicorn's 30s timeout.
BUDGET_MAX_WAIT_SECONDS = 6

# Fallback lines shown when Luna can't reply (budget near the ceiling, or a
# Groq error). Be honest and warm: say plainly that Luna can't reply right
# now and invite them to try again. Never make a human excuse ("got
# distracted", "dropped my phone", "someone's talking to me irl"), and never
# sound like a system error ("server", "error", "rate limit"). Same casual
# voice as LUNA_SYSTEM_PROMPT. These are never saved to the journal.
# Rotated randomly so repeated hits don't feel canned.
BUDGET_EXCEEDED_MESSAGES = [
    "Luna can't reply right now, give me a minute and try again? 🌿",
    "sorry, Luna's a bit slow to reply right now. try again in a minute?",
    "can't answer just this second, send it again in a minute? 🌿",
]

# Arabic equivalents, gender-neutral by design (verbal-noun phrasing, no
# gendered imperatives) — no gender substitution needed.
BUDGET_EXCEEDED_MESSAGES_AR = [
    "لا تستطيع لونا الرد الآن، ممكن المحاولة مرة أخرى بعد دقيقة؟ 🌿",
    "لونا بطيئة قليلاً في الرد الآن، ممكن المحاولة بعد دقيقة؟",
    "لا تستطيع لونا الإجابة في هذه اللحظة، ممكن إرسالها مرة أخرى بعد قليل؟ 🌿",
]


def get_fallback_message(preferred_language=None):
    """Pick a random honest "Luna can't reply right now" line, in the
    requested language (anything other than 'ar' gets English — same
    missing/unrecognized-defaults-to-English behavior used elsewhere).
    Call this fresh each time so repeated hits don't feel canned."""
    messages = BUDGET_EXCEEDED_MESSAGES_AR if preferred_language == "ar" else BUDGET_EXCEEDED_MESSAGES
    return random.choice(messages)


def _is_arabic(char):
    return (
        "\u0600" <= char <= "\u06FF" or "\u0750" <= char <= "\u077F"
        or "\u08A0" <= char <= "\u08FF" or "\uFB50" <= char <= "\uFDFF"
        or "\uFE70" <= char <= "\uFEFF"
    )


def estimate_tokens(text):
    """
    Rough, dependency-free token estimate: about 2.5 characters per token for
    Arabic and 4 for everything else. Only used until the response reports
    the real usage.
    """
    arabic = sum(1 for char in text if _is_arabic(char))
    return max(1, int(arabic / 2.5 + (len(text) - arabic) / 4))


def _load_ledger(now):
    return [e for e in cache.get(LEDGER_KEY, []) if e["at"] > now - DAY_SECONDS]


def _save_ledger(entries):
    cache.set(LEDGER_KEY, entries, timeout=DAY_SECONDS + MINUTE_SECONDS)


def _cron_count(entries, now):
    return sum(
        1 for e in entries
        if e["source"] == SOURCE_CRON and e["at"] > now - CRON_WINDOW_SECONDS
    )


def cron_requests_used():
    """Requests the nightly job has made within its current window."""
    now = time.time()
    return _cron_count(_load_ledger(now), now)


def _daily_room(entries, tokens, source, now):
    if source == SOURCE_CRON and _cron_count(entries, now) >= SAFE_CRON_REQUESTS_PER_DAY:
        return False
    return (
        len(entries) < SAFE_REQUESTS_PER_DAY
        and sum(e["tokens"] for e in entries) + tokens <= SAFE_TOKENS_PER_DAY
    )


def _minute_room(entries, tokens, now):
    recent = [e for e in entries if e["at"] > now - MINUTE_SECONDS]
    return (
        len(recent) < SAFE_REQUESTS_PER_MINUTE
        and sum(e["tokens"] for e in recent) + tokens <= SAFE_TOKENS_PER_MINUTE
    )


def check_and_reserve_budget(
    estimated_prompt_tokens: int, estimated_response_tokens: int = 180, source: str = SOURCE_CHAT
):
    """
    Call this BEFORE every attempt sent to Groq. Returns a reservation id
    (to pass to record_usage) if it's safe to proceed, or False if we're near
    a ceiling and should not call Groq.
    """
    now = time.time()
    tokens = estimated_prompt_tokens + estimated_response_tokens
    entries = _load_ledger(now)
    if not (_daily_room(entries, tokens, source, now) and _minute_room(entries, tokens, now)):
        return False

    reservation = uuid.uuid4().hex
    entries.append({"id": reservation, "at": now, "tokens": tokens, "source": source})
    _save_ledger(entries)
    return reservation


def record_usage(reservation, tokens):
    """Replaces a reservation's estimated tokens with what Groq counted."""
    entries = _load_ledger(time.time())
    for entry in entries:
        if entry["id"] == reservation:
            entry["tokens"] = tokens
            _save_ledger(entries)
            return


def check_and_reserve_budget_with_retry(
    estimated_prompt_tokens: int,
    estimated_response_tokens: int = 180,
    max_wait_seconds: float = BUDGET_MAX_WAIT_SECONDS,
    retry_interval: float = 1.5,
    source: str = SOURCE_CHAT,
):
    """
    Same contract as check_and_reserve_budget, but rides out momentary
    bursts: rechecks every retry_interval seconds until max_wait_seconds
    elapses. Fails at once when waiting can't help: a daily limit is reached,
    or the request is larger than a whole minute's allowance.
    """
    tokens = estimated_prompt_tokens + estimated_response_tokens
    deadline = time.time() + max_wait_seconds
    while True:
        reservation = check_and_reserve_budget(
            estimated_prompt_tokens, estimated_response_tokens, source
        )
        if reservation:
            return reservation
        now = time.time()
        if (
            now >= deadline
            or tokens > SAFE_TOKENS_PER_MINUTE
            or not _daily_room(_load_ledger(now), tokens, source, now)
        ):
            return False
        time.sleep(min(retry_interval, deadline - now))
