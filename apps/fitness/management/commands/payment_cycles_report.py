"""Read-only report: what the payment rules say about every client today.

Run this BEFORE deploying the new rules to see who would be asked to pay or
blocked, so the trainers can be warned. It changes nothing.

    python manage.py payment_cycles_report
    python manage.py payment_cycles_report --trainer coach
"""
from django.core.management.base import BaseCommand

from apps.fitness.models import Client
from apps.fitness.services import evaluate_client


class Command(BaseCommand):
    help = "Print each client's payment status under the current rules (read-only)."

    def add_arguments(self, parser):
        parser.add_argument("--trainer", help="Only this trainer's username.")

    def handle(self, *args, **options):
        qs = Client.objects.select_related("trainer", "payment_instruction").prefetch_related(
            "periods", "invoices"
        )
        if options.get("trainer"):
            qs = qs.filter(trainer__username=options["trainer"])
        totals: dict[str, int] = {}
        for c in qs.order_by("trainer__username", "name"):
            ev = evaluate_client(c)
            label = "deactivated" if not c.is_active else (
                "BLOCKED" if ev.blocked else ev.phase
            )
            totals[label] = totals.get(label, 0) + 1
            due = ev.due_on.isoformat() if ev.due_on else "-"
            self.stdout.write(
                f"{c.trainer.username:<14} #{c.id:<4} {c.name:<24} kind={ev.kind:<12} "
                f"phase={label:<11} due={due}"
            )
        self.stdout.write("")
        for key, value in sorted(totals.items()):
            self.stdout.write(f"{key}: {value}")
