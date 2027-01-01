import time

from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts.models import User
from therapist.groq_budget_guard import SAFE_CRON_REQUESTS_PER_DAY, cron_requests_used
from therapist.models import EntryType, JournalEntry
from therapist.services import WEEK, pregenerate_weekly_letter

# 3 live requests a minute, leaving most of the per-minute budget to chat.
CRON_PAUSE_SECONDS = 20


class Command(BaseCommand):
    help = (
        "Writes and saves Luna's letter for every account whose week just ended "
        "with at least one chat, so the app gets it without waiting on Groq. "
        "Intended to run nightly via Railway Cron."
    )

    def handle(self, *args, **options):
        # A week that just ended lies within the last two weeks.
        recent_ids = (
            JournalEntry.objects.filter(
                entry_type=EntryType.MOOD_CHAT, created_at__gte=timezone.now() - 2 * WEEK
            )
            .values_list("user_id", flat=True)
            .distinct()
        )
        # Entries from before Firebase can carry ids that aren't account ids.
        users = User.objects.filter(pk__in=[i for i in recent_ids if i.isdigit()]).order_by("pk")

        generated, skipped = 0, 0
        for user in users:
            used = cron_requests_used()
            if used >= SAFE_CRON_REQUESTS_PER_DAY:
                self.stdout.write(self.style.WARNING(
                    "Stopping: the nightly job has used its daily share of Groq requests."
                ))
                break
            if pregenerate_weekly_letter(user):
                generated += 1
            else:
                skipped += 1
            if cron_requests_used() > used:  # pause only after a real request
                time.sleep(CRON_PAUSE_SECONDS)

        self.stdout.write(
            self.style.SUCCESS(
                f"Weekly letters done: {generated} generated, {skipped} not generated."
            )
        )
