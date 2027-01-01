from django.conf import settings
from django.db import models


class EntryType(models.TextChoices):
    MOOD_CHAT = "mood_chat", "Mood chat"
    BREATHING = "breathing", "Breathing exercise"
    SUDOKU = "sudoku", "Sudoku"
    DRAWING = "drawing", "Free drawing"
    LETTER_READ = "letter_read", "Weekly letter read"


class JournalEntry(models.Model):
    user_id = models.CharField(max_length=128, db_index=True)
    entry_type = models.CharField(
        max_length=20, choices=EntryType.choices, default=EntryType.MOOD_CHAT, db_index=True
    )
    emoji = models.CharField(max_length=10, blank=True, default="")
    thoughts = models.TextField(blank=True, default="")
    ai_response = models.TextField(blank=True, default="")
    # Per-type extra data — shape depends on entry_type:
    #   breathing:   {"duration_seconds": int}
    #   sudoku:      {"solved": bool, "duration_seconds": int, "difficulty": str}
    #   drawing:     {"thumbnail_url": str}
    #   letter_read: {}
    #   mood_chat:   unused, stays {}
    payload = models.JSONField(default=dict, blank=True)
    crisis_flagged = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user_id} | {self.entry_type} - {self.emoji} {self.thoughts[:20]}".strip()

    class Meta:
        verbose_name = "JournalEntry"
        verbose_name_plural = "JournalEntries"
        indexes = [
            models.Index(fields=["user_id", "-created_at"], name="therapist_userid_created_idx"),
        ]


class ContentReportReason(models.TextChoices):
    OFFENSIVE_HARMFUL = "offensive_harmful", "Offensive or harmful"
    INACCURATE = "inaccurate", "Inaccurate or unhelpful"
    UNCOMFORTABLE = "uncomfortable", "Made me uncomfortable"
    OTHER = "other", "Other"


class ContentReportStatus(models.TextChoices):
    NEW = "new", "New"
    REVIEWED = "reviewed", "Reviewed"
    DISMISSED = "dismissed", "Dismissed"


class ContentReport(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    # Snapshotted rather than FK'd to JournalEntry: this must remain a valid
    # moderation record even if the original entry is later deleted or edited.
    reported_text = models.TextField()
    user_message = models.TextField(blank=True, default="")
    reason = models.CharField(max_length=20, choices=ContentReportReason.choices)
    comment = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=10, choices=ContentReportStatus.choices, default=ContentReportStatus.NEW
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user_id} | {self.reason} - {self.reported_text[:20]}".strip()


class WeeklyLetter(models.Model):
    """Luna's letter for one week of an account: week N covers days 7(N-1)
    to 7N after User.created_at. Written once and never regenerated. The
    stats are saved with it so they keep describing the same week."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="weekly_letters"
    )
    week_number = models.PositiveIntegerField()
    text = models.TextField()
    entry_count = models.PositiveIntegerField()
    dominant_emoji = models.CharField(max_length=10, blank=True, default="")
    streak = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user_id} | week {self.week_number}"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "week_number"], name="therapist_one_letter_per_week"
            ),
        ]
