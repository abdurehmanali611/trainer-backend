from django.core.management.base import BaseCommand

from apps.accounts.models import Trainer
from apps.gyms import services


class Command(BaseCommand):
    help = "Pull and acknowledge gym-platform events for every trainer that has a gym in the gym system."

    def handle(self, *args, **opts):
        total = 0
        for trainer in Trainer.objects.filter(gyms__in_gym_system=True).distinct():
            total += services.pull_events(trainer)
        self.stdout.write(f"Applied {total} gym events.")
