from django.conf import settings
from django.db import models

# Auto-generated TINs start with this prefix. The gym platform never issues a TIN
# that starts with it (a real TIN never starts with three zeros), so a generated
# TIN can not collide with a real branch.
RESERVED_TIN_PREFIX = "000"


class Gym(models.Model):
    """A gym the trainer works at. One per trainer is the main gym.

    `link_status` is how this gym relates to the gym platform:
      unchecked  not asked yet (or the gym backend was unreachable)
      external   the TIN is not a gym-platform branch: display only, no payments
      unlinked   the TIN is a branch but the claim did not go through
      pending    claimed, waiting for the receptionist to register the trainer
      active     registered by the receptionist: payments and machine IDs work
    """

    LINK_STATUSES = [
        ("unchecked", "Not checked"),
        ("external", "Not in the gym system"),
        ("unlinked", "Not linked"),
        ("pending", "Pending"),
        ("active", "Active"),
    ]

    trainer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="gyms"
    )
    name = models.CharField(max_length=150)
    tin = models.CharField(max_length=10)
    is_main = models.BooleanField(default=False)
    auto_generated = models.BooleanField(default=False)

    telebirr_number = models.CharField(max_length=64, blank=True)
    bank_name = models.CharField(max_length=120, blank=True)
    bank_account_name = models.CharField(max_length=120, blank=True)
    bank_account_number = models.CharField(max_length=64, blank=True)

    in_gym_system = models.BooleanField(default=False)
    link_status = models.CharField(max_length=12, choices=LINK_STATUSES, default="unchecked")
    remote_name = models.CharField(max_length=160, blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_main", "created_at", "id"]
        constraints = [
            models.UniqueConstraint(fields=["trainer", "tin"], name="uniq_gym_trainer_tin"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.tin})"


class ClientGymLink(models.Model):
    """Where a client stands at the gym platform: the machine ID and sync state."""

    STATUSES = [
        ("synced", "Synced"),
        ("not_linked", "Gym not linked yet"),
        ("error", "Sync failed"),
        ("removed", "Deactivated at the gym"),
    ]

    client = models.OneToOneField(
        "fitness.Client", on_delete=models.CASCADE, related_name="gym_link"
    )
    gym = models.ForeignKey(Gym, null=True, on_delete=models.SET_NULL, related_name="client_links")
    machine_id = models.PositiveIntegerField(null=True, blank=True)
    sync_status = models.CharField(max_length=12, choices=STATUSES, default="error")
    message = models.CharField(max_length=255, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class GymEvent(models.Model):
    """An event pulled from the gym platform. `event_id` makes processing
    idempotent and gives the pull cursor."""

    trainer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="gym_events"
    )
    event_id = models.PositiveBigIntegerField(unique=True)
    kind = models.CharField(max_length=40)
    payload = models.JSONField(default=dict, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)
