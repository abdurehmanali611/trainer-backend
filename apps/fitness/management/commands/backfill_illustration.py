"""Make every client that has no payment instruction an illustration client.

Every client must either pay through a payment instruction or be an
illustration (never pays). Clients created before that rule may have neither.

    python manage.py backfill_illustration            # dry run: only lists them
    python manage.py backfill_illustration --apply    # actually changes them

Nothing is changed without --apply.
"""
from django.core.management.base import BaseCommand

from apps.fitness.models import Client


class Command(BaseCommand):
    help = "Turn clients with no payment instruction into illustration clients."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the change.")

    def handle(self, *args, **options):
        qs = Client.objects.filter(payment_instruction__isnull=True).exclude(mode="illustrative")
        rows = list(qs.select_related("trainer"))
        if not rows:
            self.stdout.write("Nothing to do: every client has an instruction or is an illustration.")
            return
        for c in rows:
            self.stdout.write(f"  #{c.id} {c.name} (trainer {c.trainer.username}) — mode={c.mode}")
        if not options["apply"]:
            self.stdout.write(
                self.style.WARNING(f"{len(rows)} client(s) WOULD become illustration. Re-run with --apply.")
            )
            return
        updated = qs.update(mode="illustrative")
        self.stdout.write(self.style.SUCCESS(f"{updated} client(s) are now illustration clients."))
