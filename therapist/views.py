import logging

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from drf_spectacular.utils import (
    extend_schema,
    OpenApiExample,
    OpenApiResponse,
)
from .ai_model import (
    generate_ai_response,
    generate_weekly_letter,
    LunaUnavailable,
    SESSION_END_TAG,
    trigger_memory_update,
)
from .services import (
    build_weekly_letter_context,
    clear_weekly_letter_cache,
    is_weekly_letter_unlocked,
)
from .crisis import contains_crisis_language
from .crisis_ar import contains_crisis_language_ar
from .groq_budget_guard import get_fallback_message
from .luna_prompts import LunaPromptProvider
from .serializers import (
    JournalEntrySerializer,
    JournalEntryCreateSerializer,
    ActivityEntryCreateSerializer,
    ContentReportSerializer,
)
from datetime import timedelta
from django.db import transaction
from django.utils import timezone
from .models import JournalEntry
from accounts.models import User
from rest_framework.throttling import ScopedRateThrottle
from .throttles import LunaChatRateThrottle, DeleteAllJournalEntriesRateThrottle

logger = logging.getLogger(__name__)


def _fallback_response(request, emoji, thoughts, ai_response):
    """Same shape as a saved entry (every field the client reads), but
    nothing is written to the journal: id is 0 and "fallback" is True."""
    entry = JournalEntry(
        user_id=str(request.user.id),
        emoji=emoji,
        thoughts=thoughts,
        ai_response=ai_response,
        crisis_flagged=False,
        created_at=timezone.now(),
    )
    data = JournalEntrySerializer(entry).data
    data["id"] = 0
    data["fallback"] = True
    return Response(data, status=status.HTTP_200_OK)


class GenerateResponseAPIView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle, LunaChatRateThrottle]
    throttle_scope = "ai_generate"

    @extend_schema(
        tags=["Companion"],
        summary="Generate AI response",
        description="""
Send an emoji and your thoughts to Luna, your AI companion.
Luna will respond with an empathetic, supportive message.

The entry is automatically saved to your journal history.
        """,
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "emoji": {"type": "string", "example": "😔"},
                    "thoughts": {
                        "type": "string",
                        "example": "I feel overwhelmed lately",
                    },
                    "history": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "role": {"type": "string", "example": "user"},
                                "content": {"type": "string", "example": "I feel sad"},
                            },
                        },
                        "example": [],
                    },
                },
                "required": ["emoji", "thoughts"],
            }
        },
        responses={
            200: JournalEntrySerializer,
            400: OpenApiResponse(description="Missing emoji or thoughts"),
            401: OpenApiResponse(description="Authentication required"),
        },
        examples=[
            OpenApiExample(
                "Overwhelmed example",
                value={
                    "emoji": "😔",
                    "thoughts": "I feel very overwhelmed with everything lately",
                    "history": [],
                },
                request_only=True,
            ),
            OpenApiExample(
                "Happy example",
                value={
                    "emoji": "😊",
                    "thoughts": "I feel happy and grateful today!",
                    "history": [],
                },
                request_only=True,
            ),
            OpenApiExample(
                "Anxious example",
                value={
                    "emoji": "😰",
                    "thoughts": "I am anxious about my future career",
                    "history": [],
                },
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        input_serializer = JournalEntryCreateSerializer(data=request.data)
        if not input_serializer.is_valid():
            return Response(input_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        emoji = input_serializer.validated_data["emoji"]
        thoughts = input_serializer.validated_data["thoughts"]
        history = input_serializer.validated_data.get("history", [])[-10:]
        context_flag = input_serializer.validated_data.get("context_flag")

        # Both detectors always run, regardless of preferred_language: a user
        # set to 'en' may still type in Arabic and vice versa. Each is a
        # cheap regex over a short keyword list (negligible next to the
        # network-bound Groq call below), so there's no performance reason
        # to gate either one on preferred_language.
        crisis_hit_languages = []
        if contains_crisis_language(thoughts):
            crisis_hit_languages.append("en")
        if contains_crisis_language_ar(thoughts):
            crisis_hit_languages.append("ar")

        if crisis_hit_languages:
            logger.warning(
                "Crisis language detected (languages=%s) for user_id=%s",
                ",".join(crisis_hit_languages),
                request.user.id,
            )
            crisis_response = LunaPromptProvider.get_crisis_response(
                request.user.preferred_language, request.user.gender
            )
            entry = JournalEntry.objects.create(
                user_id=str(request.user.id),
                emoji=emoji,
                thoughts=thoughts,
                ai_response=crisis_response,
                crisis_flagged=True,
            )
            data = JournalEntrySerializer(entry).data
            return Response(data, status=status.HTTP_200_OK)

        try:
            ai_reply = generate_ai_response(
                emoji,
                thoughts,
                history,
                request.user.preferred_language,
                request.user.gender,
                memory_summary=request.user.memory_summary,
                context_flag=context_flag,
            )
        except LunaUnavailable:
            logger.warning("Groq budget unavailable for user_id=%s", request.user.id)
            return _fallback_response(
                request, emoji, thoughts, get_fallback_message(request.user.preferred_language)
            )
        except Exception as e:
            logger.error("Groq AI error: %s", e)
            return _fallback_response(
                request,
                emoji,
                thoughts,
                LunaPromptProvider.get_groq_error_fallback(request.user.preferred_language),
            )

        entry = JournalEntry.objects.create(
            user_id=str(request.user.id),
            emoji=emoji,
            thoughts=thoughts,
            ai_response=ai_reply,
            crisis_flagged=False,
        )

        if SESSION_END_TAG in ai_reply:
            trigger_memory_update(
                request.user.id,
                history,
                emoji,
                thoughts,
                ai_reply,
                request.user.preferred_language,
                request.user.gender,
                entry.id,
            )

        data = JournalEntrySerializer(entry).data
        return Response(data, status=status.HTTP_200_OK)


class ActivityEntryAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Companion"],
        summary="Log a non-chat activity entry",
        description="""
Records a completed activity (breathing exercise, sudoku, drawing, or weekly
letter read) to the authenticated user's journal history. No AI response is
generated.
        """,
        request=ActivityEntryCreateSerializer,
        responses={
            201: JournalEntrySerializer,
            400: OpenApiResponse(description="Invalid entry_type or payload"),
            401: OpenApiResponse(description="Authentication required"),
        },
    )
    def post(self, request):
        input_serializer = ActivityEntryCreateSerializer(data=request.data)
        if not input_serializer.is_valid():
            return Response(input_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        entry = JournalEntry.objects.create(
            user_id=str(request.user.id),
            entry_type=input_serializer.validated_data["entry_type"],
            payload=input_serializer.validated_data["payload"],
        )
        data = JournalEntrySerializer(entry).data
        return Response(data, status=status.HTTP_201_CREATED)


class ReportContentView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Companion"],
        summary="Report a Luna response",
        description="""
Flag an offensive, inaccurate, or otherwise problematic response from Luna
for moderation review.
        """,
        request=ContentReportSerializer,
        responses={
            201: OpenApiResponse(description="Report submitted"),
            400: OpenApiResponse(description="Invalid reason or missing reported_text"),
            401: OpenApiResponse(description="Authentication required"),
        },
    )
    def post(self, request):
        input_serializer = ContentReportSerializer(data=request.data)
        if not input_serializer.is_valid():
            return Response(input_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        input_serializer.save(user=request.user)
        return Response({"detail": "Report submitted."}, status=status.HTTP_201_CREATED)


class AllHistoryAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Companion"],
        summary="Get mood history",
        description="""
Returns all saved mood journal entries for the authenticated user, ordered by most recent first.

Each entry contains:
- **user_id** — the user ID the entry belongs to
- **emoji** — the mood emoji selected by the user
- **thoughts** — what the user shared
- **ai_response** — Luna's empathetic response
- **created_at** — timestamp of the entry
        """,
        responses={
            200: JournalEntrySerializer(many=True),
            401: OpenApiResponse(description="Authentication required"),
        },
        examples=[
            OpenApiExample(
                "History response",
                value=[
                    {
                        "id": 1,
                        "user_id": "1",
                        "emoji": "😔",
                        "thoughts": "I feel overwhelmed",
                        "ai_response": "It sounds like you are carrying a lot right now...",
                        "created_at": "2026-03-27T12:00:00Z",
                    },
                    {
                        "id": 2,
                        "user_id": "1",
                        "emoji": "😊",
                        "thoughts": "Feeling grateful today",
                        "ai_response": "That is beautiful! Gratitude is a powerful...",
                        "created_at": "2026-03-26T09:30:00Z",
                    },
                ],
                response_only=True,
            ),
        ],
    )
    def get(self, request):
        entries = JournalEntry.objects.filter(
            user_id=str(request.user.id)
        ).order_by("-created_at")
        return Response(JournalEntrySerializer(entries, many=True).data)


class DeleteJournalEntryAPIView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_scope = "user"

    @extend_schema(
        tags=["Companion"],
        summary="Delete a journal entry",
        description="Deletes a single journal entry owned by the authenticated user.",
        responses={
            204: OpenApiResponse(description="Entry deleted"),
            401: OpenApiResponse(description="Authentication required"),
            404: OpenApiResponse(description="Entry not found"),
        },
    )
    def delete(self, request, entry_id):
        deleted_count, _ = JournalEntry.objects.filter(
            user_id=str(request.user.id), pk=entry_id
        ).delete()
        if deleted_count == 0:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


class DeleteAllJournalEntriesAPIView(APIView):
    permission_classes = [IsAuthenticated]
    # Only the per-user class: adding ScopedRateThrottle too (same
    # "delete_all" scope, same cache key) counted every request twice.
    throttle_classes = [DeleteAllJournalEntriesRateThrottle]

    @extend_schema(
        tags=["Companion"],
        summary="Delete all journal entries",
        description="""
Permanently deletes every journal entry owned by the authenticated user,
and also clears Luna's stored memory of them and their cached weekly
letter. Requires `{"confirm": true}` in the request body to avoid accidental
bulk deletion.
        """,
        request={
            "application/json": {
                "type": "object",
                "properties": {"confirm": {"type": "boolean", "example": True}},
                "required": ["confirm"],
            }
        },
        responses={
            200: OpenApiResponse(description="Entries deleted"),
            400: OpenApiResponse(description="Missing or false 'confirm'"),
            401: OpenApiResponse(description="Authentication required"),
        },
    )
    def delete(self, request):
        if request.data.get("confirm") is not True:
            return Response(
                {"confirm": "You must send {\"confirm\": true} to delete all entries."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user_id = str(request.user.id)
        # Must run before the entries are gone — the cache key is derived
        # from their content.
        clear_weekly_letter_cache(
            user_id, request.user.preferred_language, request.user.gender
        )
        with transaction.atomic():
            deleted_count, _ = JournalEntry.objects.filter(user_id=user_id).delete()
            User.objects.filter(pk=request.user.pk).update(
                memory_summary="", memory_updated_at=None
            )
        return Response({"deleted_count": deleted_count}, status=status.HTTP_200_OK)


def calculate_streak(user_id, now=None):
    # Intentionally unfiltered by entry_type — any activity (mood_chat,
    # breathing, sudoku, drawing, letter_read) counts toward the streak,
    # per product decision. Do not add an entry_type filter here.
    now = now or timezone.now()
    today = timezone.localtime(now).date()

    dates = sorted(
        {
            timezone.localtime(dt).date()
            for dt in JournalEntry.objects.filter(user_id=str(user_id)).values_list(
                "created_at", flat=True
            )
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

class WeeklyLetterAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Companion"],
        summary="Get Luna's weekly letter",
        description=(
            "Luna's weekly letter. Written only once the account is at least 7 x 24h old "
            "and the last 7 days hold chats on at least 3 different days; otherwise "
            "`letter` is null, `reason` is `not_enough_entries` and `stats` is still returned."
        ),
        responses={
            200: OpenApiResponse(description="Weekly letter"),
            401: OpenApiResponse(description="Authentication required"),
        },
    )
    def get(self, request):
        user_id = str(request.user.id)
        week_start = timezone.now() - timedelta(days=7)
        week_end = timezone.now()

        context = build_weekly_letter_context(user_id)
        stats = {
            "entry_count": context["entries_count"],
            "dominant_emoji": context["dominant_emoji"],
            "streak": calculate_streak(user_id),
            "week_start": week_start.strftime("%Y-%m-%d"),
            "week_end": week_end.strftime("%Y-%m-%d"),
        }
        if not is_weekly_letter_unlocked(request.user):
            return Response(
                {"letter": None, "reason": "not_enough_entries", "stats": stats},
                status=200,
            )

        try:
            # If the nightly cron already warmed this user's cache tonight
            # with the same entries, this hits cache — no live Groq call.
            letter_content = generate_weekly_letter(
                context["formatted_entries"],
                context["entries_count"],
                context["dominant_emoji"],
                request.user.preferred_language,
                request.user.gender,
            )
        except Exception as e:
            letter_content = None
            logger.error("Error generating weekly letter: %s", e)

        return Response({"letter": letter_content, "stats": stats}, status=200)
