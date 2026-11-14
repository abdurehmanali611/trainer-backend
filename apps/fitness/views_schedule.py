from datetime import date, datetime

from django.utils import timezone
from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.auth import IsTrainerRole

from .models import PermissionRequest, RescheduleRequest, Session
from .serializers import (
    PermissionRequestSerializer,
    RescheduleRequestSerializer,
    SessionSerializer,
)
from .services import find_session_conflicts, notify_client, notify_trainer


def conflict_response(conflicts: list[dict]) -> Response:
    """409 carrying the conflicting rows so the client can offer
    Merge-with-existing / Cancel-existing (feature 24)."""
    return Response(
        {
            "detail": "This time conflicts with an existing schedule.",
            "code": "schedule_conflict",
            "conflicts": conflicts,
        },
        status=status.HTTP_409_CONFLICT,
    )


class SessionListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = SessionSerializer

    def get_queryset(self):
        qs = Session.objects.filter(trainer=self.request.user).select_related("client")
        day = self.request.query_params.get("date")
        if day:
            qs = qs.filter(date=day)
        start = self.request.query_params.get("from")
        end = self.request.query_params.get("to")
        if start:
            qs = qs.filter(date__gte=start)
        if end:
            qs = qs.filter(date__lte=end)
        client_id = self.request.query_params.get("client")
        if client_id:
            qs = qs.filter(client_id=client_id)
        return qs

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        client = serializer.validated_data["client"]
        # Feature 18: deactivated clients cannot be assigned sessions.
        if not client.is_active:
            return Response(
                {"detail": "This client is deactivated. Reactivate them first."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Feature 22: reject overlapping / contained windows with the
        # conflict list the UI uses to offer merge or cancel-existing.
        conflicts = find_session_conflicts(
            request.user,
            client,
            serializer.validated_data["date"],
            serializer.validated_data["time"],
            serializer.validated_data.get("end_date") or serializer.validated_data["date"],
            serializer.validated_data.get("end_time") or serializer.validated_data["time"],
        )
        if conflicts:
            return conflict_response(conflicts)
        session = serializer.save(trainer=request.user)
        # Feature 20: an ONLINE session announces itself to the client —
        # they only get the notification, no plan detail is attached. An
        # OFFLINE session carries the workout/diet detail the client opens.
        if session.is_online:
            notify_client(
                session.client,
                "Online session scheduled",
                f"Online session with your trainer on {session.date.isoformat()} at "
                f"{session.time.strftime('%H:%M')}",
                "booking",
                {"session_id": session.id},
            )
        else:
            notify_client(
                session.client,
                "Session scheduled",
                f"New session on {session.date.isoformat()} at {session.time.strftime('%H:%M')}",
                "booking",
                {"session_id": session.id},
            )
        return Response(SessionSerializer(session).data, status=status.HTTP_201_CREATED)


class SessionDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = SessionSerializer

    def get_queryset(self):
        return Session.objects.filter(trainer=self.request.user)

    def update(self, request, *args, **kwargs):
        # Feature 22: a trainer reschedule must be conflict-free too.
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        date = serializer.validated_data.get("date", instance.date)
        time = serializer.validated_data.get("time", instance.time)
        end_date = serializer.validated_data.get("end_date", instance.end_date) or date
        end_time = serializer.validated_data.get("end_time", instance.end_time) or time
        conflicts = find_session_conflicts(
            request.user,
            instance.client,
            date,
            time,
            end_date,
            end_time,
            exclude_session_ids=[instance.id],
        )
        if conflicts:
            return conflict_response(conflicts)
        self.perform_update(serializer)
        if getattr(instance, "_prefetched_objects_cache", None):
            instance._prefetched_objects_cache = {}
        return Response(serializer.data)

    def perform_update(self, serializer):
        session = serializer.save()
        notify_client(
            session.client,
            "Session updated",
            f"Your session is now {session.date.isoformat()} at {session.time.strftime('%H:%M')} "
            f"({session.get_status_display()})",
            "booking",
            {"session_id": session.id},
        )


class SessionMergeView(APIView):
    """Feature 24 — Resolve a conflict by MERGING the new session into the
    existing one: the existing schedule is kept and the new session's
    context (client, notes) is folded into its notes; the duplicate row is
    removed. POST /api/sessions/<existing_id>/merge/ {merge_id: <new_id>}"""

    permission_classes = [IsTrainerRole]

    def post(self, request, pk):
        existing = generics.get_object_or_404(Session, pk=pk, trainer=request.user)
        merge_id = request.data.get("merge_id")
        if merge_id:
            other = Session.objects.filter(pk=merge_id, trainer=request.user).first()
            if not other or other.id == existing.id:
                return Response({"detail": "merge_id must point at another session."}, status=400)
            stamp = f"{other.date.isoformat()} {other.time.strftime('%H:%M')}"
            addition = f"[Merged session — {other.client.name} ({stamp})]"
            if other.notes:
                addition += f" {other.notes}"
            existing.notes = f"{existing.notes}\n{addition}".strip()
            existing.save(update_fields=["notes"])
            other.delete()
            notify_client(
                existing.client,
                "Session merged",
                f"Your session was combined with another on {existing.date.isoformat()} at "
                f"{existing.time.strftime('%H:%M')}",
                "booking",
                {"session_id": existing.id},
            )
            return Response(SessionSerializer(existing).data)

        # Add-flow merge: fold UNSAVED proposed context (client/notes/window)
        # into the existing schedule without ever creating a duplicate row.
        from .models import Client as ClientModel

        client = (
            ClientModel.objects.filter(
                pk=request.data.get("client_id"), trainer=request.user
            ).first()
            if request.data.get("client_id")
            else None
        )
        stamp_parts = []
        if request.data.get("date"):
            stamp_parts.append(str(request.data.get("date")))
            if request.data.get("time"):
                stamp_parts.append(str(request.data.get("time"))[:5])
        stamp = " ".join(stamp_parts)
        addition = "[Merged session"
        if client:
            addition += f" — {client.name}"
        if stamp:
            addition += f" ({stamp})"
        addition += "]"
        extra_notes = str(request.data.get("notes") or "").strip()
        if extra_notes:
            addition += f" {extra_notes}"
        existing.notes = f"{existing.notes}\n{addition}".strip()
        existing.save(update_fields=["notes"])
        return Response(SessionSerializer(existing).data)


class RequestQueueView(APIView):
    """GET /api/requests/?type=reschedule|permission&status=pending"""

    permission_classes = [IsTrainerRole]

    def get(self, request):
        req_type = request.query_params.get("type", "reschedule")
        req_status = request.query_params.get("status", "pending")
        if req_type == "permission":
            qs = PermissionRequest.objects.filter(
                client__trainer=request.user, status=req_status
            ).select_related("client", "session")
            return Response(PermissionRequestSerializer(qs, many=True).data)
        qs = RescheduleRequest.objects.filter(
            client__trainer=request.user, status=req_status
        ).select_related("client", "session")
        return Response(RescheduleRequestSerializer(qs, many=True).data)


class RescheduleDecideView(APIView):
    """Feature 23 — three decisions for a client reschedule request:

    - ``decision="approve"`` (or legacy ``approve: true``): use the time the
      client requested — conflict-checked first.
    - ``decision="approve_with_reschedule"``: the trainer picks a different
      time (``new_date``/``new_time``, optional ``new_end_date``/``new_end_time``)
      — also conflict-checked.
    - ``decision="decline"`` (or legacy ``approve: false``): original time
      kept, the client sees the note.

    On a conflict the response is 409 ``{conflicts: [...]}`` so the trainer
    can choose Merge-with-existing or Cancel-existing (feature 24) and
    retry the same decision:

    - ``decision="merge"``: keep the existing schedule, fold the request's
      reason into its notes, mark the request approved.
    - Cancel-existing is done by the UI: it cancels the conflicting
      session(s) (PATCH status) and retries the original decision.
    """

    permission_classes = [IsTrainerRole]

    def post(self, request, pk):
        req = generics.get_object_or_404(
            RescheduleRequest, pk=pk, client__trainer=request.user, status="pending"
        )
        decision = str(request.data.get("decision") or (
            "approve" if request.data.get("approve") else "decline"
        )).strip()
        note = request.data.get("note", "")
        session = req.session

        if decision not in (
            "approve", "approve_with_reschedule", "decline", "merge",
        ):
            return Response(
                {
                    "detail": (
                        "decision must be approve, approve_with_reschedule, "
                        "merge or decline."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if decision in ("approve", "approve_with_reschedule"):
            if session is None:
                return Response({"detail": "The session for this request no longer exists."}, status=400)
            if decision == "approve":
                new_date, new_time = req.requested_date, req.requested_time
                new_end_date, new_end_time = None, None
            else:
                new_date = request.data.get("new_date")
                new_time = request.data.get("new_time")
                if not new_date or not new_time:
                    return Response(
                        {"detail": "Approve-with-reschedule needs new_date and new_time."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                new_end_date = request.data.get("new_end_date")
                new_end_time = request.data.get("new_end_time")

            conflicts = find_session_conflicts(
                request.user,
                req.client,
                new_date,
                new_time,
                new_end_date or new_date,
                new_end_time or new_time,
                exclude_session_ids=[session.id],
                exclude_request_id=req.id,
            )
            if conflicts:
                return conflict_response(conflicts)

            session.date = new_date
            if new_time:
                session.time = new_time
            if decision == "approve_with_reschedule":
                if new_end_date:
                    session.end_date = new_end_date
                if new_end_time:
                    session.end_time = new_end_time
                session.save(update_fields=["date", "time", "end_date", "end_time"])
            else:
                session.save(update_fields=["date", "time"])
            req.status = "approved"
            req.trainer_note = note
            req.decided_at = timezone.now()
            req.save()
            notify_client(
                req.client,
                "Reschedule approved",
                f"Your session moved to {session.date.isoformat()} "
                f"at {session.time.strftime('%H:%M')}",
                "booking",
                {"session_id": session.id},
            )
            return Response(RescheduleRequestSerializer(req).data)

        if decision == "merge":
            # Feature 24: keep the existing schedule and merge the request
            # into it (the requested slot stays as-is).
            if session is not None:
                stamp = f"{req.requested_date.isoformat()}"
                if req.requested_time:
                    stamp += f" {req.requested_time.strftime('%H:%M')}"
                addition = f"[Merged reschedule request — {stamp}]"
                if req.reason:
                    addition += f" {req.reason}"
                session.notes = f"{session.notes}\n{addition}".strip()
                session.save(update_fields=["notes"])
            req.status = "approved"
            req.trainer_note = note or "Merged into the existing schedule."
            req.decided_at = timezone.now()
            req.save()
            notify_client(
                req.client,
                "Reschedule approved",
                "Your requested slot was merged into the existing schedule.",
                "booking",
                {"session_id": session.id if session else None},
            )
            return Response(RescheduleRequestSerializer(req).data)

        # decline
        req.status = "declined"
        req.trainer_note = note
        req.decided_at = timezone.now()
        req.save()
        notify_client(
            req.client,
            "Reschedule declined",
            note or "Your trainer declined the reschedule request.",
            "booking",
        )
        return Response(RescheduleRequestSerializer(req).data)


class PermissionDecideView(APIView):
    permission_classes = [IsTrainerRole]

    def post(self, request, pk):
        req = generics.get_object_or_404(
            PermissionRequest, pk=pk, client__trainer=request.user, status="pending"
        )
        approve = bool(request.data.get("approve"))
        note = request.data.get("note", "")
        req.status = "approved" if approve else "declined"
        req.trainer_note = note
        req.decided_at = timezone.now()
        req.save()
        if approve and req.session_id and req.kind == "absent":
            session = req.session
            session.status = "canceled"
            session.save(update_fields=["status"])
        notify_client(
            req.client,
            f"{req.get_kind_display()} request {'approved' if approve else 'declined'}",
            note or f"Your {req.get_kind_display().lower()} request was {'approved' if approve else 'declined'}.",
            "request",
        )
        return Response(PermissionRequestSerializer(req).data)


class AttendanceListView(APIView):
    """GET /api/attendance/?client=&from=&to= — all clients or one."""

    permission_classes = [IsTrainerRole]

    def get(self, request):
        qs = Session.objects.filter(trainer=request.user).select_related("client")
        client_id = request.query_params.get("client")
        if client_id:
            qs = qs.filter(client_id=client_id)
        start = request.query_params.get("from")
        end = request.query_params.get("to")
        if start:
            qs = qs.filter(date__gte=start)
        if end:
            qs = qs.filter(date__lte=end)
        rows = [
            {
                "id": s.id,
                "client_id": s.client_id,
                "client_name": s.client.name,
                "date": s.date.isoformat(),
                "time": s.time.isoformat(),
                "status": s.status,
            }
            for s in qs.order_by("-date")[:500]
        ]
        summary: dict[int, dict] = {}
        for s in qs:
            row = summary.setdefault(
                s.client_id,
                {"client_id": s.client_id, "client_name": s.client.name,
                 "completed": 0, "no_show": 0, "canceled": 0, "scheduled": 0},
            )
            row[s.status] = row.get(s.status, 0) + 1
        return Response({"sessions": rows, "summary": list(summary.values())})
