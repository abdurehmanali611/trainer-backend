"""Gym portal logic: main-gym rules, TIN link check + claim, client sync, events."""
import secrets

from django.db import transaction
from django.utils import timezone

from apps.fitness.services import notify_trainer

from .link_client import LinkError, LinkUnavailable, link_request
from apps.fitness.models import Client

from .models import RESERVED_TIN_PREFIX, ClientGymLink, Gym, GymEvent


def trainer_ref(trainer) -> str:
    return f"T-{trainer.id}"


def client_ref(client) -> str:
    return f"C-{client.id}"


# ---------------------------------------------------------------- gyms / main
def generate_tin() -> str:
    """A 10-digit TIN with the reserved prefix, unused by any gym row."""
    rest = 10 - len(RESERVED_TIN_PREFIX)
    while True:
        tin = RESERVED_TIN_PREFIX + "".join(secrets.choice("0123456789") for _ in range(rest))
        if not Gym.objects.filter(tin=tin).exists():
            return tin


def is_reserved_tin(tin: str) -> bool:
    return tin.startswith(RESERVED_TIN_PREFIX)


def sync_trainer_from_main(trainer) -> None:
    """The main gym's name and bank info are the trainer's own profile data."""
    main = trainer.gyms.filter(is_main=True).first()
    if main is None:
        return
    trainer.gym_name = main.name
    trainer.bank_name = main.bank_name
    trainer.bank_account_name = main.bank_account_name
    trainer.bank_account_number = main.bank_account_number
    trainer.telebirr_number = main.telebirr_number
    trainer.save(update_fields=["gym_name", "bank_name", "bank_account_name",
                                "bank_account_number", "telebirr_number"])


@transaction.atomic
def ensure_default_gym(trainer) -> None:
    """No gym entered: the trainer's own name becomes the gym, with a generated TIN."""
    if trainer.gyms.exists():
        return
    Gym.objects.create(
        trainer=trainer, name=(trainer.full_name or trainer.username)[:150], tin=generate_tin(),
        is_main=True, auto_generated=True, link_status="external", last_checked_at=timezone.now(),
    )


@transaction.atomic
def set_main(gym: Gym) -> None:
    gym.trainer.gyms.exclude(pk=gym.pk).filter(is_main=True).update(is_main=False)
    if not gym.is_main:
        gym.is_main = True
        gym.save(update_fields=["is_main", "updated_at"])
    sync_trainer_from_main(gym.trainer)


@transaction.atomic
def delete_gym(gym: Gym) -> None:
    trainer, was_main = gym.trainer, gym.is_main
    gym.delete()
    if was_main:
        nxt = trainer.gyms.order_by("created_at", "id").first()
        if nxt:
            set_main(nxt)
        else:
            ensure_default_gym(trainer)
            sync_trainer_from_main(trainer)


# --------------------------------------------------------- link check + claim
def check_and_claim(gym: Gym) -> Gym:
    """TR-02 + TR-03: ask the gym backend whether the TIN is a branch; if so claim it.
    Never raises: failures are stored on the gym so the screen can show them."""
    gym.last_checked_at = timezone.now()
    if gym.auto_generated or is_reserved_tin(gym.tin):
        gym.in_gym_system, gym.link_status, gym.last_error = False, "external", ""
        gym.save()
        return gym
    trainer = gym.trainer
    try:
        found = link_request("GET", f"tenants/by-tin/{gym.tin}/")
        if not found.get("found"):
            gym.in_gym_system, gym.link_status = False, "external"
            gym.remote_name, gym.last_error = "", ""
        else:
            gym.in_gym_system, gym.remote_name = True, str(found.get("name", ""))[:160]
            if not trainer.phone.strip():
                gym.link_status = "unlinked"
                gym.last_error = "Add your phone number in your profile so the gym can match you."
            else:
                state = link_request("POST", "freelancers/claim/", body={
                    "tin": gym.tin, "trainer_ref": trainer_ref(trainer),
                    "full_name": trainer.full_name or trainer.username, "phone": trainer.phone,
                })
                gym.link_status = "active" if state.get("link_status") == "active" else "pending"
                gym.last_error = ""
    except LinkError as exc:
        if gym.in_gym_system:
            gym.link_status = "unlinked"
        gym.last_error = exc.detail[:255]
    except LinkUnavailable as exc:
        gym.last_error = str(exc)[:255]
    gym.save()
    return gym


def refresh_pending(trainer) -> None:
    for gym in trainer.gyms.filter(link_status__in=["unchecked", "unlinked", "pending"]):
        check_and_claim(gym)


# ------------------------------------------------------------------ payments
def fetch_payments(gym: Gym) -> dict:
    data = link_request("GET", f"freelancers/{trainer_ref(gym.trainer)}/payments/", params={"tin": gym.tin})
    new = "active" if data.get("link_status") == "active" else "pending"
    if gym.link_status != new:
        gym.link_status = new
        gym.save(update_fields=["link_status", "updated_at"])
    return data


def submit_payment(gym: Gym, request_id: int, method: str, reference: str) -> dict:
    return link_request(
        "POST", f"freelancers/{trainer_ref(gym.trainer)}/payments/{int(request_id)}/submit/",
        body={"tin": gym.tin, "method": method, "reference": reference},
    )


# -------------------------------------------------------------------- clients
def target_gym(client) -> Gym | None:
    link = ClientGymLink.objects.filter(client=client).select_related("gym").first()
    if link and link.gym_id:
        return link.gym
    gyms = client.trainer.gyms.filter(in_gym_system=True)
    return gyms.filter(is_main=True).first() or gyms.filter(link_status="active").first() or gyms.first()


def sync_client(client, gym: Gym | None = None) -> ClientGymLink | None:
    """TR-05: PUT (or DELETE when deactivated) the client at the gym backend and
    store the machine ID and a sync status. Never raises."""
    gym = gym or target_gym(client)
    link = ClientGymLink.objects.filter(client=client).first()
    if gym is None:
        return link
    if link is None:
        link = ClientGymLink(client=client)
    link.gym = gym
    try:
        if not client.is_active:
            if not link.machine_id:
                return link if link.pk else None
            link_request("DELETE", f"freelance-clients/{client_ref(client)}/", params={"tin": gym.tin})
            link.sync_status, link.message = "removed", ""
        else:
            res = link_request("PUT", f"freelance-clients/{client_ref(client)}/", body={
                "tin": gym.tin, "trainer_ref": trainer_ref(client.trainer),
                "full_name": client.name, "status": "active",
            })
            link.machine_id = int(res["machine_id"])
            link.sync_status, link.message, link.synced_at = "synced", "", timezone.now()
    except LinkError as exc:
        if exc.status == 409 and exc.code == "not_linked":
            link.sync_status, link.message = "not_linked", "Gym not linked yet"
        else:
            link.sync_status, link.message = "error", exc.detail[:255]
    except LinkUnavailable as exc:
        link.sync_status, link.message = "error", str(exc)[:255]
    link.save()
    mirror_to_client(client, link)
    return link


def mirror_to_client(client, link: ClientGymLink) -> None:
    """Write the columns trainer-client reads: gym_name, gym_machine_id, gym_sync_status."""
    Client.objects.filter(pk=client.pk).update(
        gym_name=(link.gym.name if link.gym_id else "")[:160],
        gym_machine_id=link.machine_id,
        gym_sync_status="synced" if link.sync_status == "synced" else "pending",
    )


def release_client(client) -> None:
    """The client is being deleted outright: deactivate them at the gym first."""
    link = ClientGymLink.objects.filter(client=client).select_related("gym").first()
    if link and link.gym and link.machine_id:
        try:
            link_request("DELETE", f"freelance-clients/{client_ref(client)}/", params={"tin": link.gym.tin})
        except (LinkError, LinkUnavailable):
            pass


def resync_unlinked_clients(gym: Gym) -> None:
    pending = ClientGymLink.objects.filter(gym=gym, sync_status__in=["not_linked", "error"])
    for link in pending.select_related("client"):
        sync_client(link.client, gym)


# --------------------------------------------------------------------- events
EVENT_TEXT = {
    "payment_approved": ("Gym payment approved", "The gym receptionist approved your payment."),
    "payment_rejected": ("Gym payment rejected",
                         "The gym receptionist rejected your payment. Check the reference and resubmit."),
}


def pull_events(trainer) -> int:
    """Pull and apply this trainer's gym events, then acknowledge them."""
    last = (GymEvent.objects.filter(trainer=trainer).order_by("-event_id")
            .values_list("event_id", flat=True).first() or 0)
    try:
        data = link_request("GET", "events/", params={"after": last, "trainer_ref": trainer_ref(trainer)})
    except (LinkError, LinkUnavailable):
        return 0
    ids = []
    for ev in data.get("events", []):
        ids.append(ev["id"])
        payload = ev.get("payload") or {}
        _, created = GymEvent.objects.get_or_create(
            event_id=ev["id"], defaults={"trainer": trainer, "kind": ev.get("kind", ""), "payload": payload})
        if created:
            apply_event(trainer, ev.get("kind", ""), payload)
    if ids:
        try:
            link_request("POST", "events/ack/", body={"ids": ids})
        except (LinkError, LinkUnavailable):
            pass  # already applied; the stored event ids keep a retry idempotent
    return len(ids)


def apply_event(trainer, kind: str, payload: dict) -> None:
    gym = trainer.gyms.filter(tin=str(payload.get("tin", ""))).first()
    if kind == "link_activated" and gym:
        gym.in_gym_system, gym.link_status, gym.last_error = True, "active", ""
        gym.save()
        resync_unlinked_clients(gym)
        notify_trainer(trainer, "Gym linked", f"{gym.name} registered you. Payments and door access are on.")
    elif kind == "link_removed" and gym:
        gym.link_status = "unlinked"
        gym.last_error = "The gym removed you."
        gym.save()
    elif kind in EVENT_TEXT:
        title, body = EVENT_TEXT[kind]
        notify_trainer(trainer, title, body, "payment", {"tin": payload.get("tin")})
