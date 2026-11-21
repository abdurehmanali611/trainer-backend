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


def evaluate_client(client: Client, today: date | None = None):
    """Run the shared payment-timing rules (see payment_engine.py) for a client."""
    from . import payment_engine as pe
    from .models import Payment

    today = today or date.today()
    inst = client.payment_instruction
    rule = None
    if inst is not None:
        rule = pe.InstructionRule(
            billing_cycle=inst.billing_cycle,
            cycle_from=inst.cycle_from,
            cycle_to=inst.cycle_to,
            is_prepayment=inst.is_prepayment,
            start_ask_days=inst.start_ask_days or 0,
            grace_days=inst.grace_days or 0,
            amount=float(inst.amount) if inst.amount is not None else None,
        )
    periods = [
        pe.PeriodRow(p.id, p.start_date, p.end_date, float(p.amount or 0), bool(p.is_trial))
        for p in client.periods.all()
    ]
    invoices = [
        pe.InvoiceRow(i.id, i.period_id, i.due_date, i.status, float(i.amount or 0))
        for i in client.invoices.all()
    ]
    pending = set(
        Payment.objects.filter(client=client, status="pending").values_list("invoice_id", flat=True)
    )
    return pe.evaluate(
        today,
        mode=client.mode,
        is_active=client.is_active,
        created_on=client.created_at.date(),
        instruction=rule,
        periods=periods,
        invoices=invoices,
        pending_invoice_ids=pending,
    )


def client_status_kind(client: Client, evaluation=None) -> str:
    """paid | trial | discount | illustration — what the client IS right now.

    Independent of is_active: a deactivated client keeps its kind and also
    appears under the Deactivated filter.
    """
    ev = evaluation or evaluate_client(client)
    return "paid" if ev.kind in ("paid", "none") else ev.kind


def client_paid_confirmed(client: Client, kind: str) -> bool:
    """Should a "paid" client be listed under Paid (and badged Paid)?

    A prepaid client has already paid the first cycle. A POST-paid client has
    paid nothing yet until a first invoice is paid (or forgiven), so until then
    they are simply Active and do not appear under the Paid filter.
    """
    if kind != "paid":
        return False
    inst = client.payment_instruction
    if inst is None or inst.is_prepayment:
        return True
    return client.invoices.filter(status__in=("paid", "forgiven")).exists()


def client_access_state(client: Client) -> dict:
    """
    Decide whether a client can use the app (rules: payment_engine.py).

    Returns one of:
      {state: "allowed", reason: ...}
      {state: "blocked_unpaid", invoice_id, period_id}  — asked, grace over, unpaid
    A deactivated or illustration client is always allowed in.
    """
    if client.mode == "illustrative" or not client.is_active:
        return {"state": "allowed", "reason": "illustrative" if client.mode == "illustrative" else "inactive"}

    ev = evaluate_client(client)
    if ev.needs_setup:
        return {"state": "allowed", "reason": "needs_setup"}
    if ev.kind == "trial" and not ev.required:
        return {"state": "allowed", "reason": "trial", "period_id": ev.active_period_id}
    # (a prepaid client's first paid month is asked near the END of the trial,
    # so a trial can reach the ask / grace / blocked phases too)
    if ev.blocked:
        out = {"state": "blocked_unpaid", "reason": "unpaid"}
        if ev.invoice_id:
            out["invoice_id"] = ev.invoice_id
        if ev.active_period_id:
            out["period_id"] = ev.active_period_id
        return out
    reason = {"ask": "pay_window", "grace": "grace"}.get(ev.phase, "paid" if ev.phase == "covered" else ev.phase)
    out = {"state": "allowed", "reason": reason}
    if ev.invoice_id:
        out["invoice_id"] = ev.invoice_id
    if ev.active_period_id:
        out["period_id"] = ev.active_period_id
    return out


def payment_instruction_payload(trainer) -> dict:
    return {
        "telebirr_number": trainer.telebirr_number,
        "bank_name": trainer.bank_name,
        "bank_account_name": trainer.bank_account_name,
        "bank_account_number": trainer.bank_account_number,
        "cash_note": trainer.cash_note,
    }


def payment_requirement(client: Client) -> dict:
    """What, if anything, the client must pay right now (rules: payment_engine.py).

    trial period running      -> nothing to pay, nothing asked
    discount period running   -> pay the reduced amount of that period
    otherwise                 -> the payment instruction's cycle, asked from
                                 `start_ask_days` before the due day, kept open
                                 `grace_days` after it, then blocked
    illustration/deactivated  -> never asked

    Kept in parity with the client backend's copy (apps/core/services.py).
    """
    if client.mode == "illustrative" or not client.is_active:
        return {
            "required": False,
            "amount": None,
            "source": "illustrative" if client.mode == "illustrative" else "inactive",
            "period_id": None,
            "instruction_id": None,
            "phase": "none",
        }
    ev = evaluate_client(client)
    return {
        "required": ev.required,
        "amount": (str(ev.amount) if ev.amount is not None else None)
        if (ev.required or ev.kind in ("paid", "discount"))
        else None,
        "source": ev.source,
        "period_id": ev.active_period_id,
        "instruction_id": client.payment_instruction_id
        if (ev.kind == "paid" or (ev.required and ev.pay_period_id is None))
        else None,
        "days_left": ev.days_left,
        "phase": ev.phase,
        "kind": ev.kind,
        "cycle_start": ev.cycle_start.isoformat() if ev.cycle_start else None,
        "cycle_end": ev.cycle_end.isoformat() if ev.cycle_end else None,
        "due_on": ev.due_on.isoformat() if ev.due_on else None,
        "ask_opens_on": ev.ask_opens_on.isoformat() if ev.ask_opens_on else None,
        "blocked_from": ev.blocked_from.isoformat() if ev.blocked_from else None,
        "grace_ends_on": ev.grace_ends_on.isoformat() if ev.grace_ends_on else None,
        "awaiting_approval": ev.awaiting_approval,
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
