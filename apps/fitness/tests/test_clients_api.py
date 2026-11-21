"""API tests for client status, filters and payment setup (throwaway test DB)."""
from datetime import date, timedelta

from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import Trainer
from apps.core.auth import issue_trainer_jwt
from apps.fitness.models import Client, Invoice, PaymentInstruction, SubscriptionPeriod


def today():
    return date.today()


class ClientApiTests(TestCase):
    def setUp(self):
        self.trainer = Trainer.objects.create_user(
            username="coach", email="c@example.test", password="x12345678!", full_name="Coach"
        )
        token = issue_trainer_jwt(self.trainer)["access"]
        self.api = APIClient()
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.inst = PaymentInstruction.objects.create(
            trainer=self.trainer, label="Telebirr monthly", channel="telebirr",
            telebirr_number="0911", amount=1000, billing_cycle="monthly",
            is_prepayment=True, start_ask_days=3, grace_days=2,
        )
        self.inst2 = PaymentInstruction.objects.create(
            trainer=self.trainer, label="Bank quarterly", channel="bank",
            amount=2800, billing_cycle="quarterly", is_prepayment=True,
        )

    def make(self, name="Abe", **extra):
        payload = {"name": name, "phone": "+251911000001", "email": f"{name}@example.test",
                   "payment_instruction": self.inst.id}
        payload.update(extra)
        return self.api.post("/api/clients/", payload, format="json")

    # --- creation ------------------------------------------------------
    def test_create_requires_instruction_or_illustration(self):
        res = self.api.post("/api/clients/", {"name": "X", "phone": "1", "email": "x@example.test"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("payment_instruction", res.json())

    def test_create_with_instruction_is_a_paid_client_with_no_period(self):
        res = self.make("Paid1")
        self.assertEqual(res.status_code, 201, res.content)
        client = Client.objects.get(pk=res.json()["id"])
        self.assertEqual(client.mode, "paid")
        self.assertEqual(client.payment_instruction_id, self.inst.id)
        self.assertEqual(client.periods.count(), 0)
        self.assertEqual(res.json()["status_kind"], "paid")

    def test_new_postpaid_client_is_active_not_paid_until_something_is_paid(self):
        post = PaymentInstruction.objects.create(
            trainer=self.trainer, label="Post monthly", channel="telebirr",
            telebirr_number="0911", amount=900, billing_cycle="monthly",
            is_prepayment=False, start_ask_days=3, grace_days=2,
        )
        res = self.make("Post1", payment_instruction=post.id)
        self.assertEqual(res.status_code, 201, res.content)
        self.assertFalse(res.json()["paid_confirmed"])
        cid = res.json()["id"]
        paid_ids = [c["id"] for c in self.api.get("/api/clients/?bucket=paid").json()["results"]]
        active_ids = [c["id"] for c in self.api.get("/api/clients/?bucket=active").json()["results"]]
        self.assertNotIn(cid, paid_ids)
        self.assertIn(cid, active_ids)
        # prepaid clients have already paid the first cycle
        pre = self.make("Pre1").json()
        self.assertTrue(pre["paid_confirmed"])
        # once an invoice is paid the post-paid client counts as Paid
        Invoice.objects.create(client_id=cid, amount=900, due_date=today(), status="paid")
        paid_ids = [c["id"] for c in self.api.get("/api/clients/?bucket=paid").json()["results"]]
        self.assertIn(cid, paid_ids)

    def test_create_illustration_client(self):
        res = self.make("Ill", illustration=True, payment_instruction=None)
        self.assertEqual(res.status_code, 201, res.content)
        client = Client.objects.get(pk=res.json()["id"])
        self.assertEqual(client.mode, "illustrative")
        self.assertIsNone(client.payment_instruction_id)
        self.assertEqual(res.json()["status_kind"], "illustration")

    # --- trial & discount ----------------------------------------------
    def _period(self, client_id, **body):
        base = {"client_id": client_id, "start_date": today().isoformat(),
                "end_date": (today() + timedelta(days=14)).isoformat()}
        base.update(body)
        return self.api.post("/api/periods/", base, format="json")

    def test_free_trial_makes_the_client_trial_and_hides_payment_requests(self):
        cid = self.make("Tr").json()["id"]
        res = self._period(cid, is_trial=True, amount="0")
        self.assertEqual(res.status_code, 201, res.content)
        detail = self.api.get(f"/api/clients/{cid}/").json()
        self.assertEqual(detail["status_kind"], "trial")
        self.assertEqual(detail["payment_timeline"]["phase"], "none")
        self.assertFalse(detail["is_blocked"])

    def test_discount_period_makes_the_client_discount_with_reduced_amount(self):
        cid = self.make("Di").json()["id"]
        res = self._period(cid, is_trial=False, amount="400")
        self.assertEqual(res.status_code, 201, res.content)
        detail = self.api.get(f"/api/clients/{cid}/").json()
        self.assertEqual(detail["status_kind"], "discount")
        self.assertEqual(detail["payment_timeline"]["amount"], 400.0)

    def test_trial_ending_returns_the_client_to_paid(self):
        cid = self.make("Back").json()["id"]
        client = Client.objects.get(pk=cid)
        SubscriptionPeriod.objects.create(
            client=client, start_date=today() - timedelta(days=20),
            end_date=today() - timedelta(days=6), amount=0, is_trial=True,
        )
        detail = self.api.get(f"/api/clients/{cid}/").json()
        self.assertEqual(detail["status_kind"], "paid")

    # --- the seven filters --------------------------------------------
    def _ids(self, bucket):
        res = self.api.get(f"/api/clients/?bucket={bucket}")
        self.assertEqual(res.status_code, 200, res.content)
        return {row["name"] for row in res.json()["results"]}

    def test_filters(self):
        paid = self.make("PaidOne").json()["id"]
        trial = self.make("TrialOne").json()["id"]
        disc = self.make("DiscOne").json()["id"]
        ill = self.make("IllOne", illustration=True, payment_instruction=None).json()["id"]
        off = self.make("OffOne").json()["id"]
        self._period(trial, is_trial=True, amount="0")
        self._period(disc, is_trial=False, amount="300")
        Client.objects.filter(pk=off).update(is_active=False)
        # Prepaid: the first month counts as paid, so a client is only blocked once
        # it has run out (created 40 days ago, monthly, ask 3, grace 2, never paid).
        blocked = self.make("BlockedOne").json()["id"]
        Client.objects.filter(pk=blocked).update(
            created_at=Client.objects.get(pk=blocked).created_at - timedelta(days=40)
        )

        self.assertEqual(self._ids("all"), {"PaidOne", "TrialOne", "DiscOne", "IllOne", "OffOne", "BlockedOne"})
        self.assertEqual(self._ids("active"), {"PaidOne", "TrialOne", "DiscOne", "IllOne", "BlockedOne"})
        self.assertEqual(self._ids("deactivated"), {"OffOne"})
        self.assertEqual(self._ids("trial"), {"TrialOne"})
        self.assertEqual(self._ids("illustration"), {"IllOne"})
        # Paid = not trial, not discount, not illustration (and not deactivated).
        self.assertEqual(self._ids("paid"), {"PaidOne", "BlockedOne"})
        self.assertEqual(self._ids("blocked"), {"BlockedOne"})

    # --- editing how a client pays ------------------------------------
    def test_payment_setup_can_switch_instruction_and_illustration_but_not_empty(self):
        cid = self.make("Edit").json()["id"]
        res = self.api.patch(f"/api/clients/{cid}/payment-setup/", {"illustration": False, "payment_instruction": self.inst2.id}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["payment_instruction"], self.inst2.id)
        res = self.api.patch(f"/api/clients/{cid}/payment-setup/", {"illustration": True}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status_kind"], "illustration")
        self.assertIsNone(res.json()["payment_instruction"])
        res = self.api.patch(f"/api/clients/{cid}/payment-setup/", {"illustration": False}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_payment_setup_rejects_someone_elses_instruction(self):
        other = Trainer.objects.create_user(username="other", email="o@example.test", password="x12345678!")
        foreign = PaymentInstruction.objects.create(trainer=other, label="Other", channel="cash")
        cid = self.make("Guard").json()["id"]
        res = self.api.patch(f"/api/clients/{cid}/payment-setup/", {"illustration": False, "payment_instruction": foreign.id}, format="json")
        self.assertEqual(res.status_code, 400)

    # --- dashboard ----------------------------------------------------
    def test_dashboard_counts_use_the_new_kinds(self):
        paid = self.make("D1").json()["id"]
        trial = self.make("D2").json()["id"]
        self.make("D3", illustration=True, payment_instruction=None)
        self._period(trial, is_trial=True, amount="0")
        counts = self.api.get("/api/dashboard/").json()["counts"]
        self.assertEqual(counts["paid"], 1)
        self.assertEqual(counts["trial"], 1)
        self.assertEqual(counts["illustrative"], 1)

    # --- login carries the profile photo -------------------------------
    def test_login_returns_the_full_trainer_including_avatar(self):
        from apps.platform_billing.models import TrainerBilling

        self.trainer.avatar_url = "https://example.test/me.png"
        self.trainer.save()
        # Login is gated on the trainer's own platform subscription.
        TrainerBilling.objects.create(trainer=self.trainer, is_illustration=True)
        res = APIClient().post("/api/auth/login/", {"username": "coach", "password": "x12345678!"}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["trainer"]["avatar_url"], "https://example.test/me.png")
