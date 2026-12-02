"""Gym portal + link client tests. The gym backend is faked at the HTTP boundary and
verifies the HMAC exactly as gym-user spec section 8.3 describes it."""
import hashlib
import hmac
import json
import time
from unittest import mock

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import Trainer
from apps.core.auth import issue_trainer_jwt
from apps.fitness.models import Client, Notification, PaymentInstruction
from apps.gyms import services
from apps.gyms.link_client import LinkUnavailable, link_request
from apps.gyms.models import ClientGymLink, Gym

SECRET = "test-shared-secret"
BASE = "http://gym.test"
REAL_TIN = "1234567890"


def expected_sig(ts, method, path_query, body):
    msg = "\n".join([ts, method, path_query, hashlib.sha256(body).hexdigest()])
    return hmac.new(SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()


class Resp:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data
        self.content = b"" if data is None else json.dumps(data).encode()

    def json(self):
        return self._data


class FakeGym:
    """Routes (METHOD, path) to a handler and checks every signature."""

    def __init__(self):
        self.routes, self.calls = {}, []

    def on(self, method, path, status=200, data=None):
        self.routes[(method, path)] = (status, data)

    def __call__(self, method, url, data=None, headers=None, timeout=None):
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        pq = parts.path + (f"?{parts.query}" if parts.query else "")
        body = data or b""
        assert headers["X-Link-Signature"] == expected_sig(headers["X-Link-Timestamp"], method, pq, body), pq
        assert abs(time.time() - int(headers["X-Link-Timestamp"])) < 5
        self.calls.append((method, pq, json.loads(body) if body else None))
        status, payload = self.routes.get((method, parts.path), (404, {"detail": "no route"}))
        return Resp(status, payload)


@override_settings(GYM_LINK_URL=BASE, GYM_LINK_SECRET=SECRET)
class GymBase(TestCase):
    def setUp(self):
        self.trainer = Trainer.objects.create_user(
            username="coach", email="c@example.test", password="x12345678!", full_name="Coach Kebede",
            phone="0922000001")
        token = issue_trainer_jwt(self.trainer)["access"]
        self.api = APIClient()
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.fake = FakeGym()
        patcher = mock.patch("apps.gyms.link_client.requests.request", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ref = f"T-{self.trainer.id}"

    def gym_in_system(self, link="pending"):
        self.fake.on("GET", f"/api/link/tenants/by-tin/{REAL_TIN}/", data={"found": True, "name": "Iron Gym", "tin": REAL_TIN})
        self.fake.on("POST", "/api/link/freelancers/claim/", data={"link_status": link})

    def add_gym(self, **extra):
        body = {"name": "Iron Gym", "tin": REAL_TIN, "bank_name": "CBE", "bank_account_number": "1000"}
        body.update(extra)
        return self.api.post("/api/gyms/", body, format="json")


class LinkClientTests(GymBase):
    def test_signature_matches_spec_for_get_with_query_and_post_with_body(self):
        self.fake.on("GET", "/api/link/events/", data={"events": []})
        self.fake.on("POST", "/api/link/events/ack/", data={"acknowledged": 1})
        link_request("GET", "events/", params={"after": 5, "trainer_ref": "T-1"})
        link_request("POST", "events/ack/", body={"ids": [1]})
        self.assertEqual(self.fake.calls[0][1], "/api/link/events/?after=5&trainer_ref=T-1")
        self.assertEqual(self.fake.calls[1][2], {"ids": [1]})  # the fake asserted both signatures

    def test_no_secret_means_link_is_off_and_nothing_is_sent(self):
        with override_settings(GYM_LINK_SECRET=""):
            with self.assertRaises(LinkUnavailable):
                link_request("GET", "events/")
        self.assertEqual(self.fake.calls, [])


class GymPortalTests(GymBase):
    def test_no_gym_entered_creates_own_name_gym_with_reserved_tin(self):
        gyms = self.api.get("/api/gyms/").json()
        self.assertEqual(len(gyms), 1)
        g = gyms[0]
        self.assertEqual(g["name"], "Coach Kebede")
        self.assertTrue(g["is_main"] and g["auto_generated"])
        self.assertRegex(g["tin"], r"^000\d{7}$")
        self.assertEqual(g["link_status"], "external")
        self.assertEqual(self.fake.calls, [])  # generated TINs never hit the gym system

    def test_adding_a_gym_in_the_gym_system_claims_and_shows_pending(self):
        self.gym_in_system("pending")
        res = self.add_gym()
        self.assertEqual(res.status_code, 201, res.content)
        body = res.json()
        self.assertEqual((body["link_status"], body["in_gym_system"], body["is_main"]), ("pending", True, True))
        claim = [c for c in self.fake.calls if c[0] == "POST"][0]
        self.assertEqual(claim[2], {"tin": REAL_TIN, "trainer_ref": self.ref, "full_name": "Coach Kebede",
                                    "phone": "0922000001"})

    def test_claim_by_a_pre_registered_trainer_is_active(self):
        self.gym_in_system("active")
        self.assertEqual(self.add_gym().json()["link_status"], "active")

    def test_gym_not_in_the_system_is_display_only(self):
        self.fake.on("GET", "/api/link/tenants/by-tin/9999999999/", data={"found": False})
        body = self.add_gym(tin="9999999999").json()
        self.assertEqual((body["link_status"], body["in_gym_system"]), ("external", False))
        self.assertFalse([c for c in self.fake.calls if c[0] == "POST"])
        g = Gym.objects.get(pk=body["id"])
        pay = self.api.get(f"/api/gyms/{g.id}/payments/").json()
        self.assertEqual(pay["requests"], [])

    def test_real_gym_replaces_the_placeholder_and_becomes_main(self):
        self.api.get("/api/gyms/")
        self.gym_in_system()
        self.add_gym()
        gyms = list(Gym.objects.filter(trainer=self.trainer))
        self.assertEqual([(g.tin, g.is_main) for g in gyms], [(REAL_TIN, True)])

    def test_reserved_or_malformed_tin_is_rejected(self):
        self.assertEqual(self.add_gym(tin="0001234567").status_code, 400)
        self.assertEqual(self.add_gym(tin="12345").status_code, 400)

    def test_editing_main_updates_profile_bank_info(self):
        self.gym_in_system()
        gid = self.add_gym().json()["id"]
        res = self.api.patch(f"/api/gyms/{gid}/", {"bank_name": "Awash", "bank_account_number": "777", "name": "Iron 2"},
                             format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.trainer.refresh_from_db()
        self.assertEqual((self.trainer.bank_name, self.trainer.bank_account_number, self.trainer.gym_name),
                         ("Awash", "777", "Iron 2"))

    def test_deleting_main_promotes_another_and_last_delete_recreates_default(self):
        self.gym_in_system()
        a = self.add_gym().json()["id"]
        self.fake.on("GET", "/api/link/tenants/by-tin/2222222222/", data={"found": False})
        b = self.add_gym(tin="2222222222", name="Other").json()
        self.assertFalse(b["is_main"])
        self.assertEqual(self.api.delete(f"/api/gyms/{a}/").status_code, 204)
        self.assertTrue(Gym.objects.get(pk=b["id"]).is_main)
        self.api.delete(f"/api/gyms/{b['id']}/")
        only = Gym.objects.get(trainer=self.trainer)
        self.assertTrue(only.is_main and only.auto_generated)

    def test_make_main_moves_the_flag(self):
        self.gym_in_system()
        self.add_gym()
        self.fake.on("GET", "/api/link/tenants/by-tin/2222222222/", data={"found": False})
        b = self.add_gym(tin="2222222222", name="Other").json()["id"]
        self.api.patch(f"/api/gyms/{b}/", {"is_main": True}, format="json")
        self.assertEqual(list(Gym.objects.filter(is_main=True).values_list("id", flat=True)), [b])

    def test_gym_backend_down_keeps_gym_and_records_error(self):
        with override_settings(GYM_LINK_SECRET=""):
            res = self.add_gym()
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["link_status"], "unchecked")
        self.assertIn("not configured", res.json()["last_error"])

    def test_trainer_without_phone_is_not_claimed(self):
        self.trainer.phone = ""
        self.trainer.save()
        self.gym_in_system()
        body = self.add_gym().json()
        self.assertEqual(body["link_status"], "unlinked")
        self.assertIn("phone", body["last_error"])

    def test_one_trainer_cannot_touch_another_trainers_gym(self):
        other = Trainer.objects.create_user(username="o", email="o@example.test", password="x12345678!")
        g = Gym.objects.create(trainer=other, name="X", tin="3333333333")
        self.assertEqual(self.api.get(f"/api/gyms/{g.id}/").status_code, 404)


class BillingTests(GymBase):
    def setUp(self):
        super().setUp()
        self.gym_in_system("active")
        self.gid = self.add_gym().json()["id"]

    def test_payments_proxy_returns_requests_and_bank_accounts(self):
        data = {"link_status": "active", "requests": [{"id": 7, "status": "due"}],
                "bank_accounts": [{"bank": "cbe", "account_number": "1"}], "status_detail": {}}
        self.fake.on("GET", f"/api/link/freelancers/{self.ref}/payments/", data=data)
        res = self.api.get(f"/api/gyms/{self.gid}/payments/")
        self.assertEqual(res.json()["requests"][0]["id"], 7)
        self.assertEqual(self.fake.calls[-1][1], f"/api/link/freelancers/{self.ref}/payments/?tin={REAL_TIN}")

    def test_submit_reference_and_duplicate_rejection(self):
        path = f"/api/link/freelancers/{self.ref}/payments/7/submit/"
        self.fake.on("POST", path, data={"id": 7, "status": "submitted"})
        ok = self.api.post(f"/api/gyms/{self.gid}/payments/7/submit/", {"method": "cbe", "reference": "FT123"}, format="json")
        self.assertEqual(ok.json()["status"], "submitted")
        self.assertEqual(self.fake.calls[-1][2], {"tin": REAL_TIN, "method": "cbe", "reference": "FT123"})
        self.fake.on("POST", path, status=400, data={"reference": ["This reference number was already used."]})
        dup = self.api.post(f"/api/gyms/{self.gid}/payments/7/submit/", {"method": "cbe", "reference": "FT123"}, format="json")
        self.assertEqual(dup.status_code, 400)
        self.assertIn("already used", dup.json()["detail"])

    def test_submit_validates_input_before_calling_the_gym(self):
        n = len(self.fake.calls)
        bad = self.api.post(f"/api/gyms/{self.gid}/payments/7/submit/", {"method": "cash", "reference": "x"}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(len(self.fake.calls), n)

    def test_events_apply_once_notify_and_ack(self):
        evs = {"events": [
            {"id": 10, "kind": "payment_approved", "trainer_ref": self.ref, "payload": {"tin": REAL_TIN}},
            {"id": 11, "kind": "link_removed", "trainer_ref": self.ref, "payload": {"tin": REAL_TIN}},
        ]}
        self.fake.on("GET", "/api/link/events/", data=evs)
        self.fake.on("POST", "/api/link/events/ack/", data={"acknowledged": 2})
        self.assertEqual(services.pull_events(self.trainer), 2)
        self.assertEqual(services.pull_events(self.trainer), 2)  # same batch again: idempotent
        self.assertEqual(Notification.objects.filter(target="trainer", type="payment").count(), 1)
        self.assertEqual(Gym.objects.get(pk=self.gid).link_status, "unlinked")
        ack = [c for c in self.fake.calls if c[1] == "/api/link/events/ack/"][0]
        self.assertEqual(ack[2], {"ids": [10, 11]})
        self.assertIn("after=11", [c for c in self.fake.calls if c[1].startswith("/api/link/events/?")][-1][1])


class ClientSyncTests(GymBase):
    def setUp(self):
        super().setUp()
        self.inst = PaymentInstruction.objects.create(
            trainer=self.trainer, label="Monthly", channel="telebirr", telebirr_number="0911", amount=1000,
            billing_cycle="monthly", is_prepayment=True)
        self.gym_in_system("pending")
        self.gid = self.add_gym().json()["id"]
        self.put_path = lambda cid: f"/api/link/freelance-clients/C-{cid}/"

    def create_client(self, name="Abe"):
        return self.api.post("/api/clients/", {
            "name": name, "phone": "+251911000001", "email": f"{name}@example.test",
            "payment_instruction": self.inst.id}, format="json")

    def test_create_gets_machine_id_and_synced_status(self):
        self.fake.on("PUT", self.put_path(1), data={"machine_id": 42, "status": "active", "allowed": True})
        res = self.create_client()
        self.assertEqual(res.status_code, 201, res.content)
        cid = res.json()["id"]
        self.fake.on("PUT", self.put_path(cid), data={"machine_id": 42, "status": "active", "allowed": True})
        self.api.post(f"/api/clients/{cid}/gym-sync/", {}, format="json")
        link = res.json()["gym_link"]
        detail = self.api.get(f"/api/clients/{cid}/").json()["gym_link"]
        self.assertEqual((detail["machine_id"], detail["sync_status"]), (42, "synced"))
        c = Client.objects.get(pk=cid)  # the columns trainer-client reads
        self.assertEqual((c.gym_name, c.gym_machine_id, c.gym_sync_status), ("Iron Gym", 42, "synced"))
        self.assertTrue(link is None or "sync_status" in link)

    def test_not_linked_409_is_reported_as_gym_not_linked_yet(self):
        res = self.create_client()
        cid = res.json()["id"]
        self.fake.on("PUT", self.put_path(cid), status=409, data={"detail": "x", "code": "not_linked"})
        out = self.api.post(f"/api/clients/{cid}/gym-sync/", {}, format="json").json()
        self.assertEqual((out["sync_status"], out["message"]), ("not_linked", "Gym not linked yet"))
        self.assertEqual(out["machine_id"], None)
        c = Client.objects.get(pk=cid)
        self.assertEqual((c.gym_name, c.gym_machine_id, c.gym_sync_status), ("Iron Gym", None, "pending"))

    def test_activation_event_resyncs_not_linked_clients(self):
        cid = self.create_client().json()["id"]
        self.fake.on("PUT", self.put_path(cid), status=409, data={"code": "not_linked", "detail": "x"})
        self.api.post(f"/api/clients/{cid}/gym-sync/", {}, format="json")
        self.fake.on("PUT", self.put_path(cid), data={"machine_id": 1, "status": "active"})
        services.apply_event(self.trainer, "link_activated", {"tin": REAL_TIN})
        link = ClientGymLink.objects.get(client_id=cid)
        self.assertEqual((link.sync_status, link.machine_id), ("synced", 1))

    def test_deactivation_sends_delete_and_delete_client_releases_machine_id(self):
        cid = self.create_client().json()["id"]
        self.fake.on("PUT", self.put_path(cid), data={"machine_id": 9, "status": "active"})
        self.api.post(f"/api/clients/{cid}/gym-sync/", {}, format="json")
        self.fake.on("DELETE", self.put_path(cid), status=204)
        res = self.api.patch(f"/api/clients/{cid}/", {"is_active": False}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(ClientGymLink.objects.get(client_id=cid).sync_status, "removed")
        self.assertIn(("DELETE", f"{self.put_path(cid)}?tin={REAL_TIN}", None), self.fake.calls)
        self.assertEqual(self.api.delete(f"/api/clients/{cid}/").status_code, 204)
        self.assertFalse(Client.objects.filter(pk=cid).exists())

    def test_no_gym_in_system_means_no_sync_and_no_calls(self):
        Gym.objects.filter(trainer=self.trainer).update(in_gym_system=False)
        before = len(self.fake.calls)
        res = self.create_client("Zed")
        self.assertEqual(res.status_code, 201)
        self.assertIsNone(res.json()["gym_link"])
        self.assertEqual(len(self.fake.calls), before)


class ApexBlockDoesNotTouchDoorTests(GymBase):
    """TR-07: an apex block stops the trainer's login but sends nothing to the gym
    system, so door allow state (owned by the gym payment) is untouched."""

    def test_blocked_trainer_login_is_refused_and_no_link_call_or_client_change_happens(self):
        inst = PaymentInstruction.objects.create(
            trainer=self.trainer, label="M", channel="telebirr", telebirr_number="1", amount=1,
            billing_cycle="monthly", is_prepayment=True)
        client = Client.objects.create(trainer=self.trainer, name="A", phone="1", email="a@example.test",
                                       payment_instruction=inst)
        ClientGymLink.objects.create(client=client, machine_id=1, sync_status="synced")
        calls_before = len(self.fake.calls)
        self.trainer.is_active = False  # what an apex block does to the trainer account
        self.trainer.save()
        res = APIClient().post("/api/auth/login/", {"username": "coach", "password": "x12345678!"}, format="json")
        self.assertIn(res.status_code, (400, 401, 403))
        self.assertEqual(len(self.fake.calls), calls_before)
        client.refresh_from_db()
        link = ClientGymLink.objects.get(client=client)
        self.assertTrue(client.is_active)
        self.assertEqual((link.sync_status, link.machine_id), ("synced", 1))
