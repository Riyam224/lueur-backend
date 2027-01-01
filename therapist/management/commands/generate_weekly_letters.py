import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from therapist.groq_budget_guard import SAFE_CRON_REQUESTS_PER_DAY, cron_requests_used
from therapist.models import JournalEntry
from therapist.services import warm_weekly_letter_cache

# 3 live requests a minute, leaving most of the per-minute budget to chat.
CRON_PAUSE_SECONDS = 20


class Command(BaseCommand):
    help = (
        "Pre-generates Luna's weekly letter for every user whose letter is "
        "unlocked (account 7 days old, chats on 3 days), warming the Groq response cache "
        "so the /api/companion/weekly-letter/ endpoint serves from cache "
        "during the day instead of making a live Groq call. Intended to "
        "run nightly via Railway Cron."
    )

    def handle(self, *args, **options):
        week_start = timezone.now() - timedelta(days=7)

        active_user_ids = (
            JournalEntry.objects.filter(created_at__gte=week_start)
            .values_list("user_id", flat=True)
            .distinct()
        )

        warmed, skipped = 0, 0
        for user_id in active_user_ids:
            used = cron_requests_used()
            if used >= SAFE_CRON_REQUESTS_PER_DAY:
                self.stdout.write(self.style.WARNING(
                    "Stopping: the nightly job has used its daily share of Groq requests."
                ))
                break
            if warm_weekly_letter_cache(user_id):
                warmed += 1
            else:
                skipped += 1
            if cron_requests_used() > used:  # a cached letter costs nothing
                time.sleep(CRON_PAUSE_SECONDS)

        self.stdout.write(
            self.style.SUCCESS(
                f"Weekly letter cache warm-up done: "
                f"{warmed} warmed, {skipped} not warmed."
            )
        )
