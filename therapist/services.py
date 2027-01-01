import logging
from collections import Counter
from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from accounts.models import User

from .ai_model import LunaUnavailable, _redact_crisis, generate_weekly_letter
from .groq_budget_guard import SOURCE_CHAT, SOURCE_CRON
from .models import EntryType, JournalEntry, WeeklyLetter

logger = logging.getLogger(__name__)

# Keeps the prompt inside the per-minute token budget for very active users.
LETTER_PROMPT_MAX_ENTRIES = 40
# Letter N covers week N of the account, counted from User.created_at.
WEEK = timedelta(days=7)
# After a failed Groq call, how long before that letter is tried again. It
# also stops two requests from writing the same letter at once.
LETTER_RETRY_COOLDOWN_SECONDS = 60 * 60


def calculate_streak(user_id, now=None):
    # Intentionally unfiltered by entry_type — any activity (mood_chat,
    # breathing, sudoku, drawing, letter_read) counts toward the streak,
    # per product decision. Do not add an entry_type filter here.
    now = now or timezone.now()
    today = timezone.localtime(now).date()

    dates = sorted(
        {
            timezone.localtime(dt).date()
            for dt in JournalEntry.objects.filter(
                user_id=str(user_id), created_at__lte=now
            ).values_list("created_at", flat=True)
        },
        reverse=True,
    )
    if not dates:
        return 0
    if (today - dates[0]).days > 1:
        return 0

    streak, cursor = 0, dates[0]
    for d in dates:
        if d == cursor:
            streak += 1
            cursor -= timedelta(days=1)
        elif d < cursor:
            break
    return streak


def completed_weeks(user, now=None):
    return max(0, ((now or timezone.now()) - user.created_at) // WEEK)


def week_bounds(user, number):
    """Start (inclusive) and end (exclusive) of the account's week `number`."""
    start = user.created_at + (number - 1) * WEEK
    return start, start + WEEK


def _chats_between(user_id, start, end):
    return JournalEntry.objects.filter(
        user_id=str(user_id),
        entry_type=EntryType.MOOD_CHAT,
        created_at__gte=start,
        created_at__lt=end,
    )


def _latest_week_with_a_chat(user):
    """The newest finished week holding a mood chat, or None."""
    _, last_end = week_bounds(user, completed_weeks(user))
    latest = (
        _chats_between(user.id, user.created_at, last_end).order_by("-created_at").first()
    )
    if latest is None:
        return None
    return (latest.created_at - user.created_at) // WEEK + 1


def build_weekly_letter_context(user_id, start, end):
    """The prompt and stats data for the entries in [start, end)."""
    entries = JournalEntry.objects.filter(
        user_id=str(user_id), created_at__gte=start, created_at__lt=end
    )
    # entries_count covers everything logged that week; the prompt and the
    # dominant emoji use chats only (activities carry no words or mood).
    chats = entries.filter(entry_type=EntryType.MOOD_CHAT).order_by("created_at")
    recent_chats = list(chats.reverse()[:LETTER_PROMPT_MAX_ENTRIES])[::-1]
    formatted_entries = "\n".join(
        [
            f"- {e.created_at.strftime('%A')}: felt {e.emoji}, wrote: "
            f"'{_redact_crisis(e.thoughts)[:100]}'"
            for e in recent_chats
        ]
    )
    emojis = Counter(emoji for emoji in chats.values_list("emoji", flat=True) if emoji)
    # most_common keeps first-used order on ties.
    dominant_emoji = emojis.most_common(1)[0][0] if emojis else ""

    return {
        "formatted_entries": formatted_entries,
        "entries_count": entries.count(),
        "dominant_emoji": dominant_emoji,
        "entry_ids": [e.pk for e in recent_chats],
    }


def _save_letter(user, number, entry_ids, fields):
    """Saves a just-generated letter, unless its account or the entries it
    was written from were deleted while Groq was running. Delete-all and
    account deletion lock the same user row first, so neither can slip in
    between the check and the write."""
    with transaction.atomic():
        if not User.objects.select_for_update().filter(pk=user.pk).exists():
            return None
        if JournalEntry.objects.filter(pk__in=entry_ids).count() != len(entry_ids):
            logger.info("Discarding weekly letter: entries deleted for user_id=%s", user.pk)
            return None
        letter, _ = WeeklyLetter.objects.get_or_create(
            user_id=user.pk, week_number=number, defaults=fields
        )
        return letter


def _write_letter(user, number, source):
    """Generates and saves week `number`'s letter. Returns None if it can't
    be written now."""
    claim = f"weekly_letter:claim:{user.pk}:{number}"
    if not cache.add(claim, True, LETTER_RETRY_COOLDOWN_SECONDS):
        return None  # being written, or failed recently

    # Another process may have saved it just before the claim was free.
    saved = WeeklyLetter.objects.filter(user_id=user.pk, week_number=number).first()
    if saved is not None:
        cache.delete(claim)
        return saved

    start, end = week_bounds(user, number)
    context = build_weekly_letter_context(user.pk, start, end)
    if not context["entry_ids"]:  # deleted since the week was picked
        cache.delete(claim)
        return None
    fields = {
        "entry_count": context["entries_count"],
        "dominant_emoji": context["dominant_emoji"],
        "streak": calculate_streak(user.pk, now=end),
    }
    try:
        fields["text"] = generate_weekly_letter(
            context["formatted_entries"],
            context["entries_count"],
            context["dominant_emoji"],
            user.preferred_language,
            user.gender,
            source=source,
        )
    except LunaUnavailable:
        cache.delete(claim)  # nothing was sent, so try again next time
        return None
    except Exception as exc:
        # The claim stays, as the cooldown.
        logger.error("Weekly letter failed for user_id=%s: %s", user.pk, exc)
        return None

    letter = _save_letter(user, number, context["entry_ids"], fields)
    cache.delete(claim)
    return letter


def get_weekly_letter(user):
    """Returns (letter or None, whether any finished week calls for one).

    The letter is the one for the newest finished week with a chat, written
    now if needed. Until it can be, the previous saved letter stays."""
    saved = WeeklyLetter.objects.filter(user_id=user.pk).order_by("-week_number")
    latest = saved.first()
    due = _latest_week_with_a_chat(user)
    if due is not None and (latest is None or latest.week_number < due):
        # Re-read on failure: delete-all may have removed the previous one.
        latest = _write_letter(user, due, SOURCE_CHAT) or saved.first()
    return latest, latest is not None or due is not None


def pregenerate_weekly_letter(user):
    """For the nightly job: writes the letter for the week that just ended,
    if it has a chat and isn't saved yet. Older weeks are left until the app
    asks, so the job spends nothing on accounts that stopped coming."""
    number = completed_weeks(user)
    if number < 1 or WeeklyLetter.objects.filter(user_id=user.pk, week_number=number).exists():
        return False
    if not _chats_between(user.pk, *week_bounds(user, number)).exists():
        return False
    return _write_letter(user, number, SOURCE_CRON) is not None
