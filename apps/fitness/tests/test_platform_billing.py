"""The trainer's own Apex payments: free-trial warning (10 days) and the
quarterly window (7 days before the 90-day quarter ends)."""
from datetime import date, timedelta

from django.test import TestCase

from apps.accounts.models import Trainer
from apps.platform_billing import services as ps
from apps.platform_billing.models import PlatformPayment, TrainerBilling


class PlatformBillingRules(TestCase):
    def setUp(self):
        self.trainer = Trainer.objects.create_user(
            username="t", email="t@example.test", password="x12345678!"
        )

    def billing(self, **fields):
        base = {"trainer": self.trainer, "setup_fee_etb": 15000, "quarterly_fee_etb": 5000}
        base.update(fields)
        return TrainerBilling.objects.create(**base)

    def test_constants_are_the_agreed_ones(self):
        self.assertEqual(ps.TRIAL_NOTICE_DAYS, 10)
        self.assertEqual(ps.PAYMENT_WINDOW_DAYS, 7)
        self.assertEqual(ps.QUARTER_DAYS, 90)

    def test_free_trial_states_and_warning(self):
        ends = date(2026, 6, 30)
        b = self.billing(free_trial_ends_at=ends)
        self.assertEqual(ps.billing_state(b, ends - timedelta(days=11)), "trial")
        self.assertEqual(ps.billing_state(b, ends - timedelta(days=10)), "trial_ending")
        self.assertEqual(ps.billing_state(b, ends - timedelta(days=1)), "trial_ending")
        # No warning notice before the 10-day mark…
        self.assertEqual(ps.notices(b, ends - timedelta(days=11)), [])
        # …and it carries the end date once inside it.
        notice = ps.notices(b, ends - timedelta(days=10))[0]
        self.assertEqual(notice["id"], "trial-ending")
        self.assertIn("Jun 30, 2026", notice["message"])

    def test_trial_users_are_allowed_in_then_blocked_when_it_ends_without_setup(self):
        ends = date(2026, 6, 30)
        b = self.billing(free_trial_ends_at=ends)
        self.assertTrue(ps.billing_state(b, ends - timedelta(days=1)) in ps.ALLOWED_STATES)
        self.assertEqual(ps.billing_state(b, ends), "setup_required")

    def test_quarterly_window_opens_seven_days_before_the_quarter_ends(self):
        paid_until = date(2026, 9, 30)
        b = self.billing(setup_fee_paid=True, paid_until=paid_until)
        self.assertEqual(ps.billing_state(b, paid_until - timedelta(days=8)), "active")
        self.assertEqual(ps.billing_state(b, paid_until - timedelta(days=7)), "warning")
        self.assertEqual(ps.window_opens_on(b), paid_until - timedelta(days=7))
        self.assertFalse(ps.can_submit_quarterly(b, paid_until - timedelta(days=8)))
        self.assertTrue(ps.can_submit_quarterly(b, paid_until - timedelta(days=7)))
        notice = ps.notices(b, paid_until - timedelta(days=7))[0]
        self.assertEqual(notice["id"], "renewal-window")
        self.assertIn("Sep 30, 2026", notice["message"])
        self.assertIn("Sep 23, 2026", notice["message"])  # the window-open date

    def test_expired_when_the_quarter_has_ended_unpaid(self):
        paid_until = date(2026, 9, 30)
        b = self.billing(setup_fee_paid=True, paid_until=paid_until)
        self.assertEqual(ps.billing_state(b, paid_until), "warning")  # last day still allowed
        self.assertEqual(ps.billing_state(b, paid_until + timedelta(days=1)), "expired")
        self.assertNotIn("expired", ps.ALLOWED_STATES)

    def test_exempt_and_illustration_trainers_are_never_billed(self):
        b = self.billing(is_illustration=True)
        self.assertEqual(ps.billing_state(b, date(2030, 1, 1)), "exempt")

    def test_setup_fee_gate(self):
        b = self.billing()
        self.assertEqual(ps.billing_state(b, date(2026, 1, 1)), "setup_required")
        PlatformPayment.objects.create(
            trainer=self.trainer, kind="setup", amount_etb=15000, channel="Telebirr",
            transaction_ref="TB1", status="pending",
        )
        self.assertEqual(ps.billing_state(b, date(2026, 1, 1)), "setup_pending")
