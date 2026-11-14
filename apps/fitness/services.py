"""Domain logic shared by trainer + internal client endpoints."""
from __future__ import annotations

from datetime import date

from .models import (
    Client,
    Invoice,
    Notification,
    Payment,
    PushToken,
    Session,
    SubscriptionPeriod,
)
from apps.core.utils import send_expo_push


def find_session_conflicts(
    trainer,
    client: Client,
    start_date,
    start_time,
    end_date,
    end_time,
    *,
    exclude_session_ids=(),
    exclude_request_id=None,
) -> list[dict]:
    """Feature 22: every schedule conflict a proposed window would have.

    A conflict exists when ANY of these is true against a live schedule
    (status not in canceled/declined states):

    1. The proposed [start, end) window overlaps another session's window
       (trainer's own schedule — online or offline — and the same rule
       against PENDING client reschedule requests' requested windows).
    2. The proposed START DATE falls strictly between an existing
       (multi-day) session's start and end dates — the schedule spans the
       proposed day even if the clock times would not overlap.
    3. The proposed window clashes with ANOTHER session of the SAME client
       (the client cannot be in two sessions at once, even with a different
       trainer — here the scope is this trainer's sessions of this client).

    Returns a list of conflict payloads (existing session/request id, kind,
    client name, window) — empty when the slot is free. Back-to-back is
    allowed: end == next start is NOT an overlap.
    """
    proposed_start = f"{start_date} {start_time}"
    proposed_end = f"{end_date} {end_time}"
    if str(proposed_end) <= str(proposed_start):
        # Invalid ranges are rejected by the caller; nothing to compare.
        return []

    exclude = set(exclude_session_ids or ())

    def overlaps(win_a_start: str, win_a_end: str, win_b_start: str, win_b_end: str) -> bool:
        # Pure string comparison works for ISO date/time values.
        return win_a_start < win_b_end and win_b_start < win_a_end

    def contained_by_date(existing) -> bool:
        # Rule 2: the proposed start date lands inside an existing session's
        # multi-day span (strictly between, or on an interior day).
        return (
            existing.end_date is not None
            and existing.date < start_date < existing.end_date
        )

    def as_conflict(row) -> dict:
        return {
            "id": row["id"],
            "kind": row["kind"],
            "client_name": row["client_name"],
            "date": row["date"],
            "time": row["time"],
            "end_date": row["end_date"],
            "end_time": row["end_time"],
        }

    conflicts: dict[int, dict] = {}

    # Rule 1 + 3: the trainer's sessions (this client's sessions included).
    others = Session.objects.filter(trainer=trainer).exclude(id__in=exclude).exclude(
        status__in=("canceled", "cancelled", "rejected")
    )
    for other in others:
        o_start = f"{other.date} {other.time}"
        o_end = f"{other.end_date or other.date} {other.end_time or other.time}"
        date_contained = contained_by_date(other)
        time_overlap = overlaps(proposed_start, proposed_end, o_start, o_end)
        if time_overlap or date_contained:
            # Rule 1: trainer-level window overlap (any client's session);
            # rule 2: date containment inside a multi-day schedule; rule 3
            # (same client) is a subset of the overlap check.
            conflicts[other.id] = as_conflict(
                {
                    "id": other.id,
                    "kind": "session",
                    "client_name": other.client.name,
                    "date": other.date.isoformat(),
                    "time": other.time.isoformat(),
                    "end_date": (other.end_date or other.date).isoformat(),
                    "end_time": (other.end_time or other.time).isoformat(),
                }
            )

    # Rule 1 (requests): pending reschedule requests' requested windows count
    # as booked until they are decided.
    from .models import RescheduleRequest

    pending_qs = RescheduleRequest.objects.filter(
        client__trainer=trainer, status="pending"
    ).select_related("client")
    if exclude_request_id:
        pending_qs = pending_qs.exclude(id=exclude_request_id)
    for req in pending_qs:
        if not req.requested_time:
            continue
        r_start = f"{req.requested_date} {req.requested_time}"
        r_end = f"{req.requested_date} {req.requested_time}"
        # A request's requested window: assume the same duration as its
        # original session so overlap math works.
        session = req.session
        duration = session.duration_minutes if session else 60
        from datetime import datetime, timedelta

        try:
            start_dt = datetime.combine(req.requested_date, req.requested_time)
            end_dt = start_dt + timedelta(minutes=duration)
            r_end = end_dt.strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            pass
        if overlaps(proposed_start, proposed_end, r_start, r_end):
            key = -req.id  # negative id space distinguishes requests
            conflicts[key] = {
                "id": req.id,
                "kind": "reschedule_request",
                "client_name": req.client.name,
                "date": req.requested_date.isoformat(),
                "time": req.requested_time.isoformat(),
                "end_date": req.requested_date.isoformat(),
                "end_time": r_end.split(" ", 1)[1],
            }

    return list(conflicts.values())


def client_access_state(client: Client) -> dict:
    """
    Decide whether a client can use the app.

    Returns one of:
      {state: "allowed", ...}
      {state: "blocked_unpaid", invoice: ...}   — expired period with unpaid invoice
      {state: "blocked_no_period"}              — no period covers today (contact trainer)
      {state: "blocked_trial_expired", ...}     — trial over, no paid period
    """
    from datetime import datetime

    today = date.today()

    if client.mode == "illustrative" or not client.is_active:
        return {"state": "allowed", "reason": "illustrative" if client.mode == "illustrative" else "inactive"}

    period = (
        client.periods.filter(start_date__lte=today, end_date__gte=today)
        .order_by("-end_date")
        .first()
    )
    if period:
        if period.is_trial:
            return {"state": "allowed", "reason": "trial", "period_id": period.id}
        invoice = period.invoices.order_by("-created_at").first()
        if invoice is None:
            return {"state": "allowed", "reason": "no_invoice", "period_id": period.id}
        if invoice.status in ("paid", "forgiven"):
            return {"state": "allowed", "reason": "paid", "period_id": period.id}
        # Still inside the pay window (start..end) — allowed while they pay
        if today <= period.end_date:
            return {
                "state": "allowed",
                "reason": "pay_window",
                "period_id": period.id,
                "invoice_id": invoice.id,
            }
        return {
            "state": "blocked_unpaid",
            "invoice_id": invoice.id,
            "period_id": period.id,
        }

    # Grace window — the payment instruction can keep the app open for a few
    # days after the final day of the subscription before blocking.
    grace = 0
    if client.payment_instruction_id:
        grace = client.payment_instruction.grace_days or 0
    last_period = client.periods.order_by("-end_date").first()
    if grace and last_period:
        from datetime import timedelta

        if today <= last_period.end_date + timedelta(days=grace):
            return {
                "state": "allowed",
                "reason": "grace",
                "period_id": last_period.id,
            }

    # No period covers today
    unpaid = (
        client.invoices.filter(status__in=("pending", "overdue")).order_by("-due_date").first()
    )
    if unpaid:
        return {"state": "blocked_unpaid", "invoice_id": unpaid.id}
    return {"state": "blocked_no_period"}


def payment_instruction_payload(trainer) -> dict:
    return {
        "telebirr_number": trainer.telebirr_number,
        "bank_name": trainer.bank_name,
        "bank_account_name": trainer.bank_account_name,
        "bank_account_number": trainer.bank_account_number,
        "cash_note": trainer.cash_note,
    }


def payment_requirement(client: Client) -> dict:
    """Feature 10: what, if anything, the client must pay RIGHT NOW.

    Resolves from the ACTIVE period config (the same row edit/delete operate
    on), evaluated on every read — so a config edit or delete changes the
    answer immediately, with no cache and no re-login:

      trial period (config ON) -> nothing to pay during that period
      paid config (discount)   -> pay the configured amount
      no config for today      -> the creation-time payment instruction
                                   (Client.payment_instruction, the default)

    Feature 11: the fallback to the instruction happens the moment the
    period's end date passes — the boundary is re-evaluated on every read
    (no cron, no scheduled job, so there is no gap where the old config
    still applies). `days_left` exposes that boundary for the warning state.

    Returns {required, amount, source, period_id, instruction_id, days_left}.
    Kept byte-for-byte in parity with the trainer backend's copy
    (apps/fitness/services.py) — the two repos can't share a process.
    """
    today = date.today()

    # Illustrative / deactivated clients are never asked for money.
    if client.mode == "illustrative" or not client.is_active:
        return {
            "required": False,
            "amount": None,
            "source": "illustrative",
            "period_id": None,
            "instruction_id": None,
        }

    period = (
        client.periods.filter(start_date__lte=today, end_date__gte=today)
        .order_by("-end_date")
        .first()
    )

    if period:
        # Days until the config's final day (0 on the last day itself). This is
        # the boundary the warning state flips on — feature 13 renders it.
        days_left = (period.end_date - today).days
        # Trial ON -> the client is not asked for payment in this period.
        if period.is_trial:
            return {
                "required": False,
                "amount": None,
                "source": "trial",
                "period_id": period.id,
                "instruction_id": None,
                "days_left": days_left,
            }
        invoice = period.invoices.order_by("-created_at").first()
        if invoice is not None and invoice.status in ("paid", "forgiven"):
            # Already settled for this period.
            return {
                "required": False,
                "amount": None,
                "source": "paid",
                "period_id": period.id,
                "instruction_id": None,
                "days_left": days_left,
            }
        # Paid config -> the configured amount is the ask (discount included).
        return {
            "required": True,
            "amount": str(period.amount),
            "source": "period",
            "period_id": period.id,
            "instruction_id": None,
            "days_left": days_left,
        }

    # Feature 11: no config covers today (the period's end date has passed)
    # -> the creation-time instruction takes over automatically, on read.
    # There is no cron and no scheduled job: the boundary is evaluated every
    # time this runs, so no gap is possible.
    instruction = client.payment_instruction
    if instruction is None:
        return {
            "required": False,
            "amount": None,
            "source": "no_instruction",
            "period_id": None,
            "instruction_id": None,
            "days_left": None,
        }
    return {
        "required": True,
        "amount": str(instruction.amount) if instruction.amount is not None else None,
        "source": "instruction",
        "period_id": None,
        "instruction_id": instruction.id,
        "days_left": None,
    }


def mark_overdue_invoices():
    """Management-friendly helper: flip pending invoices past due to overdue."""
    today = date.today()
    Invoice.objects.filter(status="pending", due_date__lt=today).update(status="overdue")


def notify_client(client: Client, title: str, body: str, ntype: str = "alert", data: dict | None = None):
    Notification.objects.create(
        target="client", user_id=client.id, title=title, body=body,
        type=ntype, data=data or {},
    )
    tokens = list(
        PushToken.objects.filter(user_type="client", user_id=client.id).values_list("token", flat=True)
    )
    send_expo_push(tokens, title, body, {"type": ntype, **(data or {})})


def notify_trainer(trainer, title: str, body: str, ntype: str = "alert", data: dict | None = None):
    Notification.objects.create(
        target="trainer", user_id=trainer.id, title=title, body=body,
        type=ntype, data=data or {},
    )
    tokens = list(
        PushToken.objects.filter(user_type="trainer", user_id=trainer.id).values_list("token", flat=True)
    )
    send_expo_push(tokens, title, body, {"type": ntype, **(data or {})})


def approve_payment(payment: Payment, channel: str | None = None, note: str = ""):
    from django.utils import timezone

    payment.status = "approved"
    payment.decided_at = timezone.now()
    if channel:
        payment.channel = channel
    if note:
        payment.decision_note = note
    payment.save()

    invoice = payment.invoice
    invoice.status = "paid"
    invoice.paid_at = timezone.now()
    invoice.save(update_fields=["status", "paid_at"])

    notify_client(
        payment.client,
        "Payment approved",
        f"Your payment {payment.transaction_id} was approved. Access is unlocked.",
        ntype="payment",
        data={"invoice_id": invoice.id},
    )
    return payment


def reject_payment(payment: Payment, note: str = ""):
    from django.utils import timezone

    payment.status = "rejected"
    payment.decided_at = timezone.now()
    if note:
        payment.decision_note = note
    payment.save()
    notify_client(
        payment.client,
        "Payment rejected",
        note or "Your payment could not be verified. Please contact your trainer.",
        ntype="payment",
    )
    return payment


def forgive_invoice(invoice: Invoice, note: str = ""):
    from django.utils import timezone

    invoice.status = "forgiven"
    invoice.paid_at = timezone.now()
    invoice.save(update_fields=["status", "paid_at"])
    Payment.objects.filter(invoice=invoice, status="pending").update(
        status="forgiven", decided_at=timezone.now(), decision_note=note or "Forgiven by trainer"
    )
    notify_client(
        invoice.client,
        "Payment forgiven",
        "Your trainer waived this subscription payment. You have full access.",
        ntype="payment",
        data={"invoice_id": invoice.id},
    )
    return invoice


def transfer_invoice_period(invoice: Invoice, target_period: SubscriptionPeriod):
    """Move an (already paid/forgiven) invoice's payment to another period,
    e.g. September's payment applied to October."""
    old_period_id = invoice.period_id
    invoice.period = target_period
    invoice.due_date = target_period.start_date
    invoice.amount = target_period.amount or invoice.amount
    invoice.save(update_fields=["period", "due_date", "amount"])
    # Keep target period's amount in sync with what was actually paid
    return {"old_period_id": old_period_id, "new_period_id": target_period.id}


def client_payment_payload(client: Client) -> dict:
    """Access + billing snapshot used by the client app lock screen & billing tab."""
    from apps.accounts.models import Trainer

    access = client_access_state(client)
    trainer = client.trainer
    invoice_data = None
    if access.get("invoice_id"):
        invoice = Invoice.objects.filter(id=access["invoice_id"]).first()
    elif access.get("state") == "blocked_unpaid":
        invoice = client.invoices.filter(status__in=("pending", "overdue")).first()
    else:
        invoice = None
    if invoice:
        period = invoice.period
        invoice_data = {
            "id": invoice.id,
            "amount": str(invoice.amount),
            "status": invoice.status,
            "due_date": invoice.due_date.isoformat(),
            "period": (
                {
                    "id": period.id,
                    "start_date": period.start_date.isoformat(),
                    "end_date": period.end_date.isoformat(),
                }
                if period
                else None
            ),
        }
    active_period = (
        client.periods.filter(start_date__lte=date.today(), end_date__gte=date.today())
        .order_by("-end_date")
        .first()
    )
    return {
        "access": access,
        "invoice": invoice_data,
        # Feature 10: the payment-requirement resolver (trial => none,
        # paid config => configured amount, no config => default instruction).
        "payment_requirement": payment_requirement(client),
        "active_period": (
            {
                "id": active_period.id,
                "start_date": active_period.start_date.isoformat(),
                "end_date": active_period.end_date.isoformat(),
                "is_trial": active_period.is_trial,
                "amount": str(active_period.amount),
                "package_name": active_period.package.name if active_period.package else None,
            }
            if active_period
            else None
        ),
        "payment_instructions": payment_instruction_payload(trainer),
        "mode": client.mode,
    }


def assert_within_trainer(client: Client, trainer) -> None:
    if client.trainer_id != trainer.id:
        from rest_framework.exceptions import NotFound

        raise NotFound("Client not found.")
