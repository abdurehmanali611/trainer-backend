from django.db import transaction
from rest_framework import status
from rest_framework.generics import get_object_or_404
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.auth import IsTrainerRole
from apps.fitness.models import Client

from . import services
from .link_client import LinkError, LinkUnavailable
from .models import Gym
from .serializers import ClientGymLinkSerializer, GymSerializer


def _link_failure(exc):
    if isinstance(exc, LinkError):
        return Response({**exc.body, "detail": exc.detail}, status=status.HTTP_400_BAD_REQUEST)
    return Response({"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)


def _gyms_json(request):
    return GymSerializer(request.user.gyms.all(), many=True, context={"request": request}).data


class GymListCreateView(APIView):
    permission_classes = [IsTrainerRole]

    def get(self, request):
        services.ensure_default_gym(request.user)
        return Response(_gyms_json(request))

    @transaction.atomic
    def post(self, request):
        trainer = request.user
        ser = GymSerializer(data=request.data, context={"request": request})
        ser.is_valid(raise_exception=True)
        want_main = bool(ser.validated_data.pop("is_main", False))
        # A real gym replaces the placeholder made from the trainer's own name.
        placeholders = trainer.gyms.filter(auto_generated=True)
        if trainer.gyms.count() == placeholders.count():
            placeholders.delete()
        gym = ser.save(trainer=trainer, is_main=False)
        if want_main or not trainer.gyms.filter(is_main=True).exists():
            services.set_main(gym)
        gym = services.check_and_claim(gym)
        return Response(GymSerializer(gym, context={"request": request}).data, status=status.HTTP_201_CREATED)


class GymDetailView(APIView):
    permission_classes = [IsTrainerRole]

    def _gym(self, request, pk):
        return get_object_or_404(Gym, pk=pk, trainer=request.user)

    def get(self, request, pk):
        return Response(GymSerializer(self._gym(request, pk), context={"request": request}).data)

    @transaction.atomic
    def patch(self, request, pk):
        gym = self._gym(request, pk)
        old_tin = gym.tin
        ser = GymSerializer(gym, data=request.data, partial=True, context={"request": request})
        ser.is_valid(raise_exception=True)
        want_main = ser.validated_data.pop("is_main", None)
        gym = ser.save()
        tin_changed = gym.tin != old_tin
        if tin_changed and gym.auto_generated:
            gym.auto_generated = False
            gym.save(update_fields=["auto_generated"])
        if want_main:
            services.set_main(gym)
        elif gym.is_main:
            services.sync_trainer_from_main(request.user)  # editing the main updates linked data
        if tin_changed or gym.link_status in ("unchecked", "unlinked"):
            if tin_changed:
                gym.in_gym_system, gym.link_status = False, "unchecked"
            gym = services.check_and_claim(gym)
        return Response(GymSerializer(gym, context={"request": request}).data)

    def delete(self, request, pk):
        services.delete_gym(self._gym(request, pk))
        return Response(status=status.HTTP_204_NO_CONTENT)


class GymSyncView(APIView):
    """Pull gym events and re-check gyms that are not active yet."""

    permission_classes = [IsTrainerRole]

    def post(self, request):
        services.ensure_default_gym(request.user)
        services.refresh_pending(request.user)
        applied = services.pull_events(request.user)
        return Response({"events": applied, "gyms": _gyms_json(request)})


class GymPaymentsView(APIView):
    permission_classes = [IsTrainerRole]

    def get(self, request, pk):
        gym = get_object_or_404(Gym, pk=pk, trainer=request.user)
        if not gym.in_gym_system:
            return Response({"link_status": "external", "requests": [], "bank_accounts": [], "status_detail": None})
        try:
            return Response(services.fetch_payments(gym))
        except (LinkError, LinkUnavailable) as exc:
            return _link_failure(exc)


class GymPaymentSubmitView(APIView):
    permission_classes = [IsTrainerRole]

    def post(self, request, pk, request_id):
        gym = get_object_or_404(Gym, pk=pk, trainer=request.user)
        method = str(request.data.get("method", "")).strip()
        reference = str(request.data.get("reference", "")).strip()
        if method not in ("telebirr", "cbe"):
            return Response({"method": ["Choose Telebirr or CBE."]}, status=status.HTTP_400_BAD_REQUEST)
        if not reference:
            return Response({"reference": ["Enter the reference number."]}, status=status.HTTP_400_BAD_REQUEST)
        try:
            return Response(services.submit_payment(gym, request_id, method, reference))
        except (LinkError, LinkUnavailable) as exc:
            return _link_failure(exc)


class ClientGymSyncView(APIView):
    """(Re)send one client to the gym backend and return the machine ID + status."""

    permission_classes = [IsTrainerRole]

    def post(self, request, pk):
        client = get_object_or_404(Client, pk=pk, trainer=request.user)
        gym = None
        if request.data.get("gym_id"):
            gym = get_object_or_404(Gym, pk=request.data["gym_id"], trainer=request.user, in_gym_system=True)
        link = services.sync_client(client, gym)
        return Response(ClientGymLinkSerializer(link).data if link else None)
