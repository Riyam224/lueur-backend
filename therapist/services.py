import logging
from collections import Counter
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from accounts.models import User

from .ai_model import _redact_crisis, _weekly_letter_cache_key, generate_weekly_letter
from .groq_budget_guard import SOURCE_CRON
from .models import EntryType, JournalEntry

logger = logging.getLogger(__name__)

# Keeps the prompt inside the per-minute token budget for very active users.
LETTER_PROMPT_MAX_ENTRIES = 40


def build_weekly_letter_context(user_id):
    """
    Gathers the same 7-day window data the weekly-letter endpoint uses.
    Returns None if there aren't enough entries (< 2) to write a letter.
    """
    week_start = timezone.now() - timedelta(days=7)
    entries = JournalEntry.objects.filter(
        user_id=str(user_id), created_at__gte=week_start
    ).order_by("created_at")
    entries_count = entries.count()

    if entries_count < 2:
        return None

    # entries_count covers everything logged this week; the prompt and the
    # dominant emoji use chats only (activities carry no words or mood).
    chats = entries.filter(entry_type=EntryType.MOOD_CHAT)
    recent_chats = reversed(chats.order_by("-created_at")[:LETTER_PROMPT_MAX_ENTRIES])
    formatted_entries = "\n".join(
        [
            f"- {e.created_at.strftime('%A')}: felt {e.emoji}, wrote: "
            f"'{_redact_crisis(e.thoughts)[:100]}'"
            for e in recent_chats
        ]
    )
    emojis = Counter(emoji for emoji in chats.values_list("emoji", flat=True) if emoji)
    # most_common keeps first-used order on ties, so the cache key is the
    # same in every process.
    dominant_emoji = emojis.most_common(1)[0][0] if emojis else ""

    return {
        "formatted_entries": formatted_entries,
        "entries_count": entries_count,
        "dominant_emoji": dominant_emoji,
    }


def clear_weekly_letter_cache(user_id, preferred_language, gender):
    """
    Deletes the cached weekly letter built from the user's current entries.
    Must run BEFORE those entries are deleted — the cache key is a hash of
    the entry content, so it can't be rebuilt afterwards. Copies cached
    from an older set of entries can't be found this way and simply expire
    (WEEKLY_LETTER_CACHE_TIMEOUT); they're no longer served, since the
    endpoint always rebuilds the key from the current entries.
    """
    context = build_weekly_letter_context(user_id)
    if context is None:
        return
    cache.delete(
        _weekly_letter_cache_key(
            context["formatted_entries"],
            context["entries_count"],
            context["dominant_emoji"],
            preferred_language,
            gender,
        )
    )


def warm_weekly_letter_cache(user_id):
    """
    Pre-generates (or refreshes) the cached weekly letter for one user,
    so a later request from the app hits the cache instead of calling
    Groq live. Safe to call from a nightly cron.
    """
    context = build_weekly_letter_context(user_id)
    if context is None:
        return False

    preferred_language, gender = None, None
    user = User.objects.filter(id=user_id).only("preferred_language", "gender").first()
    if user is not None:
        preferred_language = user.preferred_language
        gender = user.gender

    try:
        generate_weekly_letter(
            context["formatted_entries"],
            context["entries_count"],
            context["dominant_emoji"],
            preferred_language,
            gender,
            source=SOURCE_CRON,
        )
        return True
    except Exception as exc:
        logger.error("Weekly letter warm-up failed for user %s: %s", user_id, exc)
        return False
