from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Sum
from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.auth import IsTrainerRole

from .models import (
    Client,
    Invoice,
    Payment,
    PaymentInstruction,
    SubscriptionPackage,
    SubscriptionPeriod,
)
from .serializers import (
    InvoiceSerializer,
    PaymentInstructionSerializer,
    PaymentSerializer,
    SubscriptionPackageSerializer,
    SubscriptionPeriodSerializer,
)
from .services import (
    approve_payment,
    forgive_invoice,
    reject_payment,
    transfer_invoice_period,
)


class PackageListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = SubscriptionPackageSerializer

    def get_queryset(self):
        return SubscriptionPackage.objects.filter(trainer=self.request.user, is_active=True)

    def perform_create(self, serializer):
        serializer.save(trainer=self.request.user)


class PackageDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = SubscriptionPackageSerializer

    def get_queryset(self):
        return SubscriptionPackage.objects.filter(trainer=self.request.user)


class PeriodListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = SubscriptionPeriodSerializer

    def get_queryset(self):
        qs = SubscriptionPeriod.objects.filter(client__trainer=self.request.user)
        client_id = self.request.query_params.get("client")
        if client_id:
            qs = qs.filter(client_id=client_id)
        return qs.select_related("client", "package")

    def create(self, request, *args, **kwargs):
        client = generics.get_object_or_404(
            Client, pk=request.data.get("client_id"), trainer=request.user
        )
        package = SubscriptionPackage.objects.filter(
            pk=request.data.get("package_id"), trainer=request.user
        ).first()
        start = request.data.get("start_date")
        end = request.data.get("end_date")
        # JSON booleans are the contract; tolerate "true"/"1" strings too, but
        # never let a crafted "false" string coerce into a truthy trial.
        raw_trial = request.data.get("is_trial", False)
        is_trial = raw_trial is True or str(raw_trial).lower() in ("true", "1")
        if not start or not end:
            return Response(
                {"detail": "start_date and end_date are required."}, status=400
            )
        try:
            amount = Decimal(
                str(request.data.get("amount", package.price if package else 0))
            )
        except (InvalidOperation, ValueError):
            return Response({"detail": "amount must be a number."}, status=400)
        # Feature 8: mirror the Add-period form rules — a free trial is always
        # 0 (and uneditable), a paid period must be greater than 0.
        if is_trial and amount != 0:
            return Response(
                {"detail": "A free-trial period must have amount 0."}, status=400
            )
        if not is_trial and amount <= 0:
            return Response(
                {"detail": "A paid period needs an amount greater than 0."},
                status=400,
            )
        # Feature 9: (client, start_date, end_date) is the period's identity —
        # reject a duplicate range with a clear message BEFORE hitting the DB
        # constraint (and catch the race below).
        if SubscriptionPeriod.objects.filter(
            client=client, start_date=start, end_date=end
        ).exists():
            return Response(
                {
                    "detail": "This client already has a subscription period "
                    "for that date range."
                },
                status=400,
            )
        try:
            period = SubscriptionPeriod.objects.create(
                client=client,
                package=package,
                start_date=start,
                end_date=end,
                amount=amount,
                is_trial=is_trial,
            )
        except IntegrityError:
            # Two simultaneous saves of the same range — the DB constraint
            # is the source of truth.
            return Response(
                {
                    "detail": "This client already has a subscription period "
                    "for that date range."
                },
                status=400,
            )
        # A discount is paid once, at its end, only for POST-PAID clients. Prepaid
        # clients already paid the discounted price, so there is nothing to bill.
        inst = client.payment_instruction
        if not is_trial and inst is not None and not inst.is_prepayment:
            Invoice.objects.create(
                client=client, period=period, amount=amount, due_date=start
            )
        return Response(SubscriptionPeriodSerializer(period).data, status=201)


class PeriodDetailView(generics.RetrieveUpdateDestroyAPIView):
    """Feature 9: edit / delete a saved subscription period.

    Enforces the same amount rules as create (trial == 0, paid > 0), the same
    uniqueness key (excluding the period being edited), and keeps the period's
    PENDING invoice in sync:

      - flip to trial      -> the pending invoice is deleted
      - paid amount change -> pending invoice amount follows
      - trial -> paid      -> a pending invoice is created when none exists

    Paid/forgiven invoice history is never rewritten. DELETE drops pending
    invoices (they'd be meaningless without the period) and lets the FK's
    SET_NULL detach any remaining ones.
    """

    permission_classes = [IsTrainerRole]
    serializer_class = SubscriptionPeriodSerializer

    def get_queryset(self):
        return SubscriptionPeriod.objects.filter(
            client__trainer=self.request.user
        ).select_related("client", "package")

    def _validate(self, request, period):
        """Return (error_response | None, parsed fields)."""
        data = request.data
        start = data.get("start_date", period.start_date)
        end = data.get("end_date", period.end_date)
        if not start or not end:
            return (
                Response(
                    {"detail": "start_date and end_date are required."},
                    status=400,
                ),
                None,
            )
        # Same tolerant-but-strict trial parsing as create.
        if "is_trial" in data:
            raw_trial = data.get("is_trial")
            is_trial = raw_trial is True or str(raw_trial).lower() in ("true", "1")
        else:
            is_trial = period.is_trial
        if "amount" in data:
            try:
                amount = Decimal(str(data.get("amount")))
            except (InvalidOperation, ValueError):
                return (
                    Response({"detail": "amount must be a number."}, status=400),
                    None,
                )
        else:
            amount = period.amount
        if is_trial and amount != 0:
            return (
                Response(
                    {"detail": "A free-trial period must have amount 0."},
                    status=400,
                ),
                None,
            )
        if not is_trial and amount <= 0:
            return (
                Response(
                    {"detail": "A paid period needs an amount greater than 0."},
                    status=400,
                ),
                None,
            )
        clash = SubscriptionPeriod.objects.filter(
            client_id=period.client_id, start_date=start, end_date=end
        ).exclude(pk=period.pk)
        if clash.exists():
            return (
                Response(
                    {
                        "detail": "This client already has a subscription period "
                        "for that date range."
                    },
                    status=400,
                ),
                None,
            )
        return None, {"start_date": start, "end_date": end,
                      "is_trial": is_trial, "amount": amount}

    def update(self, request, *args, **kwargs):
        period = self.get_object()
        # Manual validation for both PUT and PATCH: any field absent from the
        # payload keeps its current value.
        err, fields = self._validate(request, period)
        if err is not None:
            return err

        try:
            with transaction.atomic():
                period.start_date = fields["start_date"]
                period.end_date = fields["end_date"]
                period.is_trial = fields["is_trial"]
                period.amount = fields["amount"]
                period.save()

                pending = Invoice.objects.filter(period=period, status="pending")
                if period.is_trial:
                    # No billing for a free trial.
                    pending.delete()
                elif pending.exists():
                    # Paid: the pending invoice mirrors the current amount.
                    pending.update(amount=period.amount)
                elif (
                    not Invoice.objects.filter(period=period).exists()
                    and period.client.payment_instruction is not None
                    and not period.client.payment_instruction.is_prepayment
                ):
                    # trial -> discount with NO invoice for this period (post-paid
                    # clients only): create one. Paid/forgiven history is kept.
                    Invoice.objects.create(
                        client=period.client,
                        period=period,
                        amount=period.amount,
                        due_date=period.start_date,
                    )
        except IntegrityError:
            # Concurrent edit landing on the same range — constraint wins.
            return Response(
                {
                    "detail": "This client already has a subscription period "
                    "for that date range."
                },
                status=400,
            )
        return Response(SubscriptionPeriodSerializer(period).data)

    def perform_destroy(self, instance):
        # Pending invoices die with the period; paid/forgiven history is kept
        # and detached (Invoice.period -> SET_NULL).
        Invoice.objects.filter(period=instance, status="pending").delete()
        instance.delete()


class InvoiceListView(generics.ListAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = InvoiceSerializer

    def get_queryset(self):
        qs = Invoice.objects.filter(client__trainer=self.request.user).select_related(
            "client", "period"
        )
        inv_status = self.request.query_params.get("status")
        if inv_status and inv_status != "all":
            qs = qs.filter(status=inv_status)
        client_id = self.request.query_params.get("client")
        if client_id:
            qs = qs.filter(client_id=client_id)
        return qs


class InvoiceDetailView(generics.RetrieveAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = InvoiceSerializer

    def get_queryset(self):
        return Invoice.objects.filter(client__trainer=self.request.user).select_related(
            "client", "period"
        ).prefetch_related("payments")


class InvoiceForgiveView(APIView):
    permission_classes = [IsTrainerRole]

    def post(self, request, pk):
        invoice = generics.get_object_or_404(
            Invoice, pk=pk, client__trainer=request.user
        )
        forgive_invoice(invoice, note=request.data.get("note", ""))
        return Response(InvoiceSerializer(invoice).data)


class InvoiceTransferView(APIView):
    """Move this invoice's payment to another subscription period (Sep -> Oct)."""

    permission_classes = [IsTrainerRole]

    def post(self, request, pk):
        invoice = generics.get_object_or_404(
            Invoice, pk=pk, client__trainer=request.user
        )
        target = generics.get_object_or_404(
            SubscriptionPeriod,
            pk=request.data.get("target_period_id"),
            client__trainer=request.user,
        )
        result = transfer_invoice_period(invoice, target)
        return Response(
            {"detail": "Invoice transferred.", **result, "invoice": InvoiceSerializer(invoice).data}
        )


class PaymentListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = PaymentSerializer

    def get_queryset(self):
        qs = Payment.objects.filter(client__trainer=self.request.user).select_related(
            "client", "invoice"
        )
        pay_status = self.request.query_params.get("status")
        if pay_status:
            qs = qs.filter(status=pay_status)
        return qs

    def create(self, request, *args, **kwargs):
        """Trainer can also record a manual payment (e.g. cash collected in person)."""
        invoice = generics.get_object_or_404(
            Invoice, pk=request.data.get("invoice_id"), client__trainer=request.user
        )
        # Feature 12: same contract as the client's portal — the transaction
        # id is the payment evidence, so it can't be blank.
        transaction_id = (request.data.get("transaction_id") or "").strip()
        if not transaction_id:
            return Response(
                {"detail": "transaction_id is required."}, status=400
            )
        channel = request.data.get("channel", "telebirr")
        if channel not in ("telebirr", "cbe", "others"):
            channel = "telebirr"
        payment = Payment.objects.create(
            invoice=invoice,
            client=invoice.client,
            transaction_id=transaction_id,
            channel=channel,
            status="pending",
        )
        return Response(PaymentSerializer(payment).data, status=201)


class PaymentDecideView(APIView):
    permission_classes = [IsTrainerRole]

    def post(self, request, pk):
        payment = generics.get_object_or_404(
            Payment, pk=pk, client__trainer=request.user, status="pending"
        )
        if request.data.get("forgive"):
            forgive_invoice(payment.invoice, note=request.data.get("note", ""))
            return Response({"detail": "Invoice forgiven."})
        if request.data.get("approve"):
            approve_payment(payment, channel=request.data.get("channel"),
                           note=request.data.get("note", ""))
        else:
            # Feature 14: a rejection must always carry a reason — the UI
            # blocks an empty one, and the API enforces it too.
            note = (request.data.get("note") or "").strip()
            if not note:
                return Response(
                    {"detail": "A reason is required to reject a payment."},
                    status=400,
                )
            reject_payment(payment, note=note)
        return Response(PaymentSerializer(payment).data)


class BillingSummaryView(APIView):
    permission_classes = [IsTrainerRole]

    def get(self, request):
        today = date.today()
        month_start = today.replace(day=1)
        qs = Payment.objects.filter(client__trainer=request.user, status="approved")
        month_qs = qs.filter(decided_at__date__gte=month_start)
        collected = month_qs.aggregate(total=Sum("invoice__amount"))["total"] or 0
        pending = Payment.objects.filter(client__trainer=request.user, status="pending").count()
        pending_amount = (
            Payment.objects.filter(client__trainer=request.user, status="pending")
            .aggregate(total=Sum("invoice__amount"))["total"]
            or 0
        )
        overdue = Invoice.objects.filter(client__trainer=request.user, status="overdue").count()
        by_channel = (
            month_qs.values("channel")
            .annotate(total=Sum("invoice__amount"))
            .order_by("channel")
        )
        return Response(
            {
                "collected_this_month": float(collected),
                "pending_payments": pending,
                "pending_amount": float(pending_amount),
                "overdue_invoices": overdue,
                "by_channel": [
                    {"channel": r["channel"], "total": float(r["total"] or 0)}
                    for r in by_channel
                ],
            }
        )


class PaymentInstructionListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = PaymentInstructionSerializer

    def get_queryset(self):
        return PaymentInstruction.objects.filter(trainer=self.request.user)

    def perform_create(self, serializer):
        serializer.save(trainer=self.request.user)


class PaymentInstructionDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsTrainerRole]
    serializer_class = PaymentInstructionSerializer

    def get_queryset(self):
        return PaymentInstruction.objects.filter(trainer=self.request.user)
