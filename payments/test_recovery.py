from decimal import Decimal
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from .models import PaymentTransaction
from .views import PaystackWebhookView


class PaymentRecoveryTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="recovery_a", email="recovery-a@example.com", password="test-password-123")
        self.other = User.objects.create_user(username="recovery_b", email="recovery-b@example.com", password="test-password-123")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.payment = self.make("NPP-RECOVERY-A")

    def make(self, reference, **kwargs):
        fields = dict(user=self.user, amount=Decimal("100.00"), platform="mobile", status="failed", recovery_status="abandoned")
        fields.update(kwargs)
        return PaymentTransaction.objects.create(reference=reference, **fields)

    def dismiss(self, reference=None):
        return self.client.post(reverse("payment_recovery_dismiss"), {"reference": reference or self.payment.reference}, format="json")

    def delete(self, reference=None):
        return self.client.delete(reverse("payment_recovery_delete", args=[reference or self.payment.reference]))

    def listing(self):
        response = self.client.get(reverse("payment_recovery"))
        self.assertEqual(response.status_code, 200)
        return response.data["results"]

    def test_list_scope_and_minimal_fields(self):
        self.make("NPP-OTHER", user=self.other)
        self.make("NPP-WEB", platform="web")
        self.make("NPP-SUCCESS", status="success")
        self.make("NPP-LEGACY", platform="legacy", recovery_status="unconfirmed")
        records = self.listing()
        self.assertEqual({r["reference"] for r in records}, {self.payment.reference, "NPP-LEGACY"})
        self.assertNotIn("authorization_url", records[0])

    def test_dismiss_delete_idempotent_and_financial_record_retained(self):
        self.assertEqual(self.delete().status_code, 409)
        self.assertEqual(self.dismiss().status_code, 200)
        self.payment.refresh_from_db()
        timestamp = self.payment.dismissed_at
        self.assertIsNotNone(timestamp)
        self.assertEqual(self.dismiss().status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.dismissed_at, timestamp)
        self.assertEqual(len(self.listing()), 1)
        self.assertEqual(self.delete().status_code, 204)
        self.assertEqual(self.delete().status_code, 204)
        self.assertEqual(self.listing(), [])
        self.payment.refresh_from_db()
        self.assertIsNotNone(self.payment.recovery_deleted_at)
        self.assertEqual(self.payment.status, "failed")
        self.assertEqual(self.payment.amount, Decimal("100.00"))

    def test_other_account_cannot_mutate(self):
        self.client.force_authenticate(self.other)
        self.assertEqual(self.dismiss().status_code, 404)
        self.assertEqual(self.delete().status_code, 404)
        self.assertEqual(self.listing(), [])

    def test_unconfirmed_pending_reversed_and_success_not_dismissible(self):
        for financial, recovery in [("pending", "pending"), ("failed", "unconfirmed"), ("failed", "reversed"), ("success", "success")]:
            with self.subTest(financial=financial, recovery=recovery):
                PaymentTransaction.objects.filter(pk=self.payment.pk).update(status=financial, recovery_status=recovery, dismissed_at=timezone.now())
                self.assertEqual(self.dismiss().status_code, 409)
                self.assertEqual(self.delete().status_code, 409)

    def test_anonymous_denied(self):
        self.client.force_authenticate(None)
        for response in [self.client.get(reverse("payment_recovery")), self.dismiss(), self.delete()]:
            self.assertIn(response.status_code, (401, 403))

    def test_verification_persists_abandoned(self):
        PaymentTransaction.objects.filter(pk=self.payment.pk).update(status="pending", recovery_status="unconfirmed")
        with patch("payments.views.PaystackService.verify_transaction", return_value={"status": True, "data": {"reference": self.payment.reference, "status": "abandoned"}}):
            response = self.client.post(reverse("verify_payment"), {"reference": self.payment.reference}, format="json")
        self.assertEqual(response.status_code, 400)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.recovery_status, "abandoned")
        self.assertEqual(self.payment.status, "failed")

    def test_deleted_payment_can_still_receive_late_success(self):
        self.assertEqual(self.dismiss().status_code, 200)
        self.assertEqual(self.delete().status_code, 204)
        self.user.wallet.refresh_from_db()
        before = self.user.wallet.balance
        event = {"reference": self.payment.reference, "status": "success", "currency": "NGN", "amount": 10000}
        for _ in range(2):
            response = PaystackWebhookView._handle_charge_success(event_data=event, payload={})
            self.assertEqual(response.status_code, 200)
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance, before + Decimal("100.00"))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "success")
        self.assertEqual(self.payment.recovery_status, "success")
        self.assertIsNotNone(self.payment.recovery_deleted_at)
        self.assertEqual(self.listing(), [])
