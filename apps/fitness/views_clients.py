from datetime import date

from django.db.models import Max
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.auth import IsTrainerRole
from apps.gyms.services import release_client, sync_client

from .models import (
    Achievement,
    Client,
    FoodDiaryEntry,
    Measurement,
    PersonalRecord,
    ProgressPhoto,
    Session,
    SetLog,
    WaterLog,
)
from .serializers import (
    ClientCreateSerializer,
    ClientDetailSerializer,
    ClientListSerializer,
    FoodDiaryEntrySerializer,
    MeasurementSerializer,
    PersonalRecordSerializer,
    ProgressPhotoSerializer,
    WaterLogSerializer,
)
from .services import (
    assert_within_trainer,
    client_access_state,
    client_paid_confirmed,
    client_status_kind,
    evaluate_client,
    notify_client,
)


def trainer_clients_queryset(request):
    """Active clients — the default for pickers and dashboards."""
    return Client.objects.filter(trainer=request.user, is_active=True)


def listable_clients_queryset(request):
    """Feature 18: deactivated clients STAY LISTED (marked inactive).
    Honors ?status=active|inactive|all (default active for pickers)."""
    status_param = (request.query_params.get("status") or "active").lower()
    qs = Client.objects.filter(trainer=request.user)
    if status_param == "inactive":
        return qs.filter(is_active=False)
    if status_param == "all":
        return qs
    return qs.filter(is_active=True)


class ClientListView(generics.ListCreateAPIView):
    permission_classes = [IsTrainerRole]
    search_fields = ("name", "phone", "email")

    def get_serializer_class(self):
        if self.request.method == "POST":
            return ClientCreateSerializer
        return ClientListSerializer

    def get_queryset(self):
        # Feature 18: deactivated clients stay listed; pickers pass
        # ?status=active to exclude them from assignment flows.
        qs = listable_clients_queryset(self.request)
        bucket = (self.request.query_params.get("bucket") or "").lower()
        if bucket:
            qs = self._apply_bucket(qs, bucket)
        mode = self.request.query_params.get("mode")
        if mode:
            qs = qs.filter(mode=mode)
        access = self.request.query_params.get("access")
        if access == "blocked":
            ids = [c.id for c in qs if client_access_state(c)["state"] != "allowed"]
            qs = qs.filter(id__in=ids)
        elif access == "inactive":
            threshold = self.request.user.inactive_days_threshold or 7
            today = date.today()
            # Same rule as the dashboard card: inactivity must *surpass* the
            # trainer's limit, counted from the last completed session (or the
            # day the client joined if they never had one).
            last_completed = {
                row["client_id"]: row["last"]
                for row in Session.objects.filter(client__in=qs, status="completed")
                .values("client_id")
                .annotate(last=Max("date"))
            }
            ids = [
                c.id
                for c in qs
                if (today - (last_completed.get(c.id) or c.created_at.date())).days > threshold
            ]
            qs = qs.filter(id__in=ids)
        search = self.request.query_params.get("search")
        if search:
            from django.db.models import Q

            qs = qs.filter(
                Q(name__icontains=search)
                | Q(phone__icontains=search)
                | Q(email__icontains=search)
            )
        return qs

    # The seven list filters. They overlap on purpose (a paid client is also
    # active; a deactivated client is also in All).
    #   all           every client, deactivated ones included
    #   active        not deactivated
    #   deactivated   deactivated by the trainer
    #   paid          active, not in a free trial, not on a discount, not illustration
    #   trial         active and inside a free-trial period right now
    #   illustration  active illustration clients (they never pay)
    #   blocked       active clients asked to pay whose grace has run out
    def _apply_bucket(self, qs, bucket):
        base = Client.objects.filter(trainer=self.request.user)
        if bucket == "all":
            return base
        if bucket == "active":
            return base.filter(is_active=True)
        if bucket == "deactivated":
            return base.filter(is_active=False)
        if bucket in ("paid", "trial", "discount", "illustration", "blocked"):
            ids = []
            for c in base.filter(is_active=True).prefetch_related("periods", "invoices"):
                ev = evaluate_client(c)
                kind = client_status_kind(c, ev)
                if bucket == "blocked":
                    if ev.blocked:
                        ids.append(c.id)
                elif bucket == "paid":
                    if client_paid_confirmed(c, kind):
                        ids.append(c.id)
                elif kind == bucket:
                    ids.append(c.id)
            return base.filter(id__in=ids)
        return qs

    def list(self, request, *args, **kwargs):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        serializer = ClientListSerializer(page, many=True)
        return self.get_paginated_response(serializer.data)

    def create(self, request, *args, **kwargs):
        serializer = ClientCreateSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        client = serializer.save()
        notify_client(
            client,
            "Welcome!",
            "Your trainer set up your account. Log in with the OTP they shared.",
        )
        sync_client(client)  # gym link: machine ID + sync status (never raises)
        return Response(ClientDetailSerializer(client).data, status=status.HTTP_201_CREATED)


class ClientDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = ClientDetailSerializer

    def get_queryset(self):
        # Inactive clients stay reachable for reactivation / detail.
        return Client.objects.filter(trainer=self.request.user)

    def perform_update(self, serializer):
        client = serializer.save()
        sync_client(client)  # name / active-state changes reach the gym; deactivation sends DELETE

    def perform_destroy(self, instance):
        """Feature 19: the trash icon deletes the client completely —
        every trace is gone. All direct FKs to Client cascade (sessions,
        reschedule/permission requests, periods, invoices, payments, chat,
        diary, water, measurements, photos, PRs, streaks, achievements);
        Notification and PushToken reference the client by plain integer
        columns, so they are cleared explicitly. The old OTP/credential
        dies with the row — re-registering creates a brand-new client."""
        from .models import Notification, PushToken

        release_client(instance)
        Notification.objects.filter(target="client", user_id=instance.id).delete()
        PushToken.objects.filter(user_type="client", user_id=instance.id).delete()
        instance.delete()


class ClientOtpView(APIView):
    """Feature 5: Reset — issue a fresh unique OTP and clear the
    'has logged in at least once' flag so the OTP becomes visible again
    (until the client logs in with the new OTP)."""

    permission_classes = [IsTrainerRole]

    def post(self, request, pk):
        client = generics.get_object_or_404(trainer_clients_queryset(request), pk=pk)
        from .models import generate_unique_otp

        client.otp = generate_unique_otp()
        client.credential = ""
        client.must_change_credential = True
        client.first_login_at = None
        client.save(
            update_fields=[
                "otp", "credential", "must_change_credential", "first_login_at",
            ]
        )
        return Response({"otp": client.otp})


class ClientPaymentSetupView(APIView):
    """Change HOW a client pays: another payment instruction, or make them an
    illustration client (who never pays). There is deliberately no delete —
    every client always has one of the two.

    PATCH {illustration: true}                      -> illustration client
    PATCH {illustration: false, payment_instruction: <id>}
                                                    -> paying client on that instruction
    """

    permission_classes = [IsTrainerRole]

    def patch(self, request, pk):
        from .models import PaymentInstruction

        client = generics.get_object_or_404(Client.objects.filter(trainer=request.user), pk=pk)
        raw = request.data.get("illustration", client.mode == "illustrative")
        illustration = raw is True or str(raw).lower() in ("true", "1")
        if illustration:
            client.mode = "illustrative"
            client.payment_instruction = None
        else:
            instruction_id = request.data.get("payment_instruction")
            if not instruction_id:
                return Response(
                    {"detail": "Choose a payment instruction, or mark the client as an illustration."},
                    status=400,
                )
            instruction = PaymentInstruction.objects.filter(
                pk=instruction_id, trainer=request.user
            ).first()
            if instruction is None:
                return Response({"detail": "That payment instruction is not yours."}, status=400)
            client.mode = "paid"
            client.payment_instruction = instruction
        client.save(update_fields=["mode", "payment_instruction"])
        client.refresh_from_db()
        return Response(ClientDetailSerializer(client).data)


class ClientModeView(APIView):
    permission_classes = [IsTrainerRole]

    def post(self, request, pk):
        client = generics.get_object_or_404(trainer_clients_queryset(request), pk=pk)
        mode = request.data.get("mode")
        if mode not in ("paid", "trial", "illustrative"):
            return Response({"detail": "Invalid mode."}, status=400)
        client.mode = mode
        client.save(update_fields=["mode"])
        return Response(ClientDetailSerializer(client).data)


class MeasurementListView(generics.ListCreateAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = MeasurementSerializer

    def get_queryset(self):
        return Measurement.objects.filter(
            client__trainer=self.request.user, client_id=self.kwargs["pk"]
        )

    def perform_create(self, serializer):
        client = generics.get_object_or_404(
            trainer_clients_queryset(self.request), pk=self.kwargs["pk"]
        )
        serializer.save(client=client)
        m = serializer.instance
        if m.weight is not None:
            client.current_weight = m.weight
        if m.body_fat is not None:
            client.body_fat = m.body_fat
        client.save(update_fields=["current_weight", "body_fat"])


class ProgressPhotoListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = ProgressPhotoSerializer

    def get_queryset(self):
        return ProgressPhoto.objects.filter(
            client__trainer=self.request.user, client_id=self.kwargs["pk"]
        )

    def perform_create(self, serializer):
        client = generics.get_object_or_404(
            trainer_clients_queryset(self.request), pk=self.kwargs["pk"]
        )
        photo = serializer.save(client=client)
        ach, created = Achievement.objects.get_or_create(client=client, key="first_photo")
        if created:
            notify_client(client, "Achievement unlocked!", "First progress photo 📸", "achievement")


class ProgressPhotoDeleteView(generics.DestroyAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = ProgressPhotoSerializer
    queryset = ProgressPhoto.objects.all()


class PersonalRecordListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = PersonalRecordSerializer

    def get_queryset(self):
        return PersonalRecord.objects.filter(
            client__trainer=self.request.user, client_id=self.kwargs["pk"]
        )

    def perform_create(self, serializer):
        client = generics.get_object_or_404(
            trainer_clients_queryset(self.request), pk=self.kwargs["pk"]
        )
        PersonalRecord.objects.filter(
            client=client, exercise__iexact=serializer.validated_data["exercise"]
        ).delete()
        serializer.save(client=client)


class FoodDiaryReviewView(generics.ListAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = FoodDiaryEntrySerializer

    def get_queryset(self):
        qs = FoodDiaryEntry.objects.filter(
            client__trainer=self.request.user, client_id=self.kwargs["pk"]
        )
        day = self.request.query_params.get("date")
        if day:
            qs = qs.filter(date=day)
        return qs


class FoodDiaryFeedbackView(APIView):
    permission_classes = [IsTrainerRole]

    def post(self, request, pk, entry_id):
        entry = generics.get_object_or_404(
            FoodDiaryEntry, id=entry_id, client__trainer=request.user, client_id=pk
        )
        entry.trainer_feedback = request.data.get("feedback", "")
        entry.status = "reviewed"
        entry.save(update_fields=["trainer_feedback", "status"])
        notify_client(
            entry.client,
            "Meal reviewed",
            entry.trainer_feedback or "Your trainer reviewed your food diary.",
            "alert",
        )
        return Response(FoodDiaryEntrySerializer(entry).data)


class WaterLogReviewView(APIView):
    permission_classes = [IsTrainerRole]

    def get(self, request, pk):
        qs = WaterLog.objects.filter(client__trainer=request.user, client_id=pk)
        day = request.query_params.get("date")
        if day:
            qs = qs.filter(date=day)
        return Response(WaterLogSerializer(qs, many=True).data)

    def post(self, request, pk, log_id=None):
        if log_id:
            log = generics.get_object_or_404(
                WaterLog, id=log_id, client__trainer=request.user, client_id=pk
            )
            log.trainer_feedback = request.data.get("feedback", "")
            log.reviewed = True
            log.save(update_fields=["trainer_feedback", "reviewed"])
            return Response(WaterLogSerializer(log).data)
        return Response({"detail": "log_id required"}, status=400)


class ClientAttendanceView(APIView):
    permission_classes = [IsTrainerRole]

    def get(self, request, pk):
        from .models import PermissionRequest, Session

        sessions = Session.objects.filter(client_id=pk, trainer=request.user)
        status_filter = request.query_params.get("status")
        if status_filter:
            sessions = sessions.filter(status=status_filter)
        rows = [
            {
                "id": s.id,
                "date": s.date.isoformat(),
                "time": s.time.isoformat(),
                "status": s.status,
                "duration_minutes": s.duration_minutes,
            }
            for s in sessions[:200]
        ]
        permissions = PermissionRequest.objects.filter(client_id=pk, trainer=request.user)
        return Response(
            {
                "sessions": rows,
                "permissions": [
                    {
                        "id": p.id,
                        "date": p.date.isoformat(),
                        "kind": p.kind,
                        "status": p.status,
                        "reason": p.reason,
                    }
                    for p in permissions[:100]
                ],
            }
        )


class ClientWorkoutProgressView(APIView):
    permission_classes = [IsTrainerRole]

    def get(self, request, pk):
        day = request.query_params.get("date")
        qs = SetLog.objects.filter(client_id=pk, client__trainer=request.user)
        if day:
            qs = qs.filter(date=day)
        logs = list(qs.order_by("date")[:500])
        by_day: dict[str, int] = {}
        for log in logs:
            key = log.date.isoformat()
            by_day[key] = by_day.get(key, 0) + (1 if log.completed else 0)
        return Response(
            {
                "by_day": [{"date": k, "sets": v} for k, v in sorted(by_day.items())],
                "logs": [
                    {
                        "date": log.date.isoformat(),
                        "exercise": log.exercise_name,
                        "set_index": log.set_index,
                        "weight": log.weight,
                        "reps": log.reps,
                        "completed": log.completed,
                    }
                    for log in logs[:100]
                ],
            }
        )
