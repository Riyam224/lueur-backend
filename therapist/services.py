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
# A letter unlocks once the account is a week old and the last week holds
# chats on this many different days (server TIME_ZONE).
MIN_CHAT_DAYS_FOR_LETTER = 3
LETTER_MIN_ACCOUNT_AGE = timedelta(days=7)
LETTER_WINDOW = timedelta(days=7)


def is_weekly_letter_unlocked(user):
    now = timezone.now()
    if now - user.created_at < LETTER_MIN_ACCOUNT_AGE:
        return False
    chat_times = JournalEntry.objects.filter(
        user_id=str(user.id),
        entry_type=EntryType.MOOD_CHAT,
        created_at__gte=now - LETTER_WINDOW,
    ).values_list("created_at", flat=True)
    chat_days = {timezone.localdate(created_at) for created_at in chat_times}
    return len(chat_days) >= MIN_CHAT_DAYS_FOR_LETTER


def build_weekly_letter_context(user_id):
    """
    Gathers the same 7-day window data the weekly-letter endpoint uses. It
    doesn't decide whether a letter may be written: see
    is_weekly_letter_unlocked().
    """
    week_start = timezone.now() - LETTER_WINDOW
    entries = JournalEntry.objects.filter(
        user_id=str(user_id), created_at__gte=week_start
    ).order_by("created_at")
    entries_count = entries.count()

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
    # Entries from before Firebase can carry ids that aren't account ids.
    user = User.objects.filter(id=user_id).first() if str(user_id).isdigit() else None
    if user is None or not is_weekly_letter_unlocked(user):
        return False

    context = build_weekly_letter_context(user_id)
    try:
        generate_weekly_letter(
            context["formatted_entries"],
            context["entries_count"],
            context["dominant_emoji"],
            user.preferred_language,
            user.gender,
            source=SOURCE_CRON,
        )
        return True
    except Exception as exc:
        logger.error("Weekly letter warm-up failed for user %s: %s", user_id, exc)
        return False
