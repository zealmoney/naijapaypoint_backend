import uuid
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework import status

from .models import PaymentTransaction
from .serializers import InitializePaymentSerializer, PaymentTransactionSerializer
from .services import PaystackService

from wallets.services import WalletService
from notifications.services import NotificationService
from referrals.models import Referral, ReferralProfile
from notifications.email_service import EmailNotificationService

import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.db import transaction as database_transaction
from django.utils import timezone
from rest_framework.permissions import AllowAny

from guest_checkout.models import GuestTransaction

from django.http import HttpResponseRedirect


class MobileAppRedirect(HttpResponseRedirect): allowed_schemes = ["http", "https", "naijapaypointmobile"]

from urllib.parse import urlencode

from transactions.models import Transaction

from django.db.models import Sum

from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

REFERRAL_BONUS_AMOUNT = Decimal("100.00")
REFERRAL_FUNDING_THRESHOLD = Decimal("5000.00")

def award_referral_bonus_if_eligible(user):
    """
    Award the referral bonus once the referred user has
    cumulatively funded at least ₦5,000 through successful
    wallet-funding payments.

    Spending from the wallet does not reduce referral progress.
    """

    referral = (
        Referral.objects
        .select_for_update()
        .select_related("referrer")
        .filter(
            referred_user=user,
            bonus_paid=False,
        )
        .first()
    )

    if not referral:
        return False

    total_successful_funding = (
        PaymentTransaction.objects
        .filter(
            user=user,
            status="success",
        )
        .aggregate(
            total=Sum("amount")
        )["total"]
        or Decimal("0.00")
    )

    if (
        total_successful_funding
        < REFERRAL_FUNDING_THRESHOLD
    ):
        return False

    referrer_wallet = (
        referral.referrer.wallet
    )

    bonus_reference = (
        f"REF-BONUS-{referral.id}"
    )

    WalletService.credit_wallet(
        wallet=referrer_wallet,
        amount=REFERRAL_BONUS_AMOUNT,
        reference=bonus_reference,
        description=(
            "Referral bonus for inviting "
            f"{user.email}"
        ),
    )

    referral.bonus_paid = True
    referral.bonus_amount = (
        REFERRAL_BONUS_AMOUNT
    )

    referral.save(
        update_fields=[
            "bonus_paid",
            "bonus_amount",
        ]
    )

    referral_profile, _ = (
        ReferralProfile.objects
        .get_or_create(
            user=referral.referrer
        )
    )

    referral_profile.total_bonus_earned += (
        REFERRAL_BONUS_AMOUNT
    )

    referral_profile.save(
        update_fields=[
            "total_bonus_earned"
        ]
    )

    NotificationService.create_notification(
        user=referral.referrer,
        notification_type="wallet",
        title="Referral Bonus Earned",
        message=(
            f"You earned "
            f"₦{REFERRAL_BONUS_AMOUNT} "
            f"for inviting {user.email}."
        ),
        metadata={
            "reference":
                bonus_reference,
            "referred_user":
                user.email,
            "amount":
                str(
                    REFERRAL_BONUS_AMOUNT
                ),
            "qualification_amount":
                str(
                    total_successful_funding
                ),
        },
    )

    return True

def ensure_wallet_funding_transaction(payment, user):
    canonical_tx, created = (
        Transaction.objects.get_or_create(
            reference=payment.reference,
            defaults={
                "user": user,
                "service_type":
                    "wallet_funding",
                "amount": payment.amount,
                "status": "success",
                "provider": "paystack",
                "provider_reference":
                    payment.reference,
                "description":
                    "Wallet funding via Paystack",
                "metadata": {
                    "payment_transaction_id":
                        payment.id,
                    "payment_method":
                        "paystack",
                    "source":
                        "wallet_funding",
                },
            },
        )
    )

    if created:
        return canonical_tx

    identity_matches = (
        canonical_tx.user_id == user.id
        and canonical_tx.service_type
        == "wallet_funding"
        and canonical_tx.amount
        == payment.amount
        and canonical_tx.provider
        == "paystack"
    )

    if not identity_matches:
        raise ValueError(
            "Conflicting canonical transaction "
            "for wallet funding reference."
        )

    if (
        canonical_tx.provider_reference
        and canonical_tx.provider_reference
        != payment.reference
    ):
        raise ValueError(
            "Conflicting provider reference "
            "for wallet funding transaction."
        )

    changed_fields = []

    if canonical_tx.status != "success":
        canonical_tx.status = "success"
        changed_fields.append("status")

    if not canonical_tx.provider_reference:
        canonical_tx.provider_reference = (
            payment.reference
        )
        changed_fields.append(
            "provider_reference"
        )

    metadata = canonical_tx.metadata or {}

    expected_payment_id = (
        metadata.get("payment_transaction_id")
    )

    if (
        expected_payment_id is not None
        and expected_payment_id != payment.id
    ):
        raise ValueError(
            "Conflicting payment transaction "
            "for wallet funding reference."
        )

    if expected_payment_id is None:
        canonical_tx.metadata = {
            **metadata,
            "payment_transaction_id":
                payment.id,
            "payment_method":
                "paystack",
            "source":
                "wallet_funding",
        }
        changed_fields.append("metadata")

    if changed_fields:
        canonical_tx.save(
            update_fields=changed_fields
        )

    return canonical_tx

class InitializePaymentView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = InitializePaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        amount = serializer.validated_data["amount"]
        platform = serializer.validated_data["platform"]

        reference = f"NPP-{uuid.uuid4().hex[:16].upper()}"

        if platform == "mobile":
            backend_url = settings.BACKEND_PUBLIC_URL.strip().rstrip("/")
            parsed_url = urlsplit(backend_url)

            if (
                parsed_url.scheme != "https"
                or not parsed_url.hostname
                or parsed_url.username is not None
                or parsed_url.password is not None
                or parsed_url.port is not None
                or parsed_url.path not in ("", "/")
                or parsed_url.query
                or parsed_url.fragment
            ):
                return Response(
                    {
                        "detail": (
                            "Mobile payment callback is not configured correctly."
                        )
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )

            callback_url = (
                f"{backend_url}/api/payments/mobile-callback/"
            )
        else:
            callback_url = f"{settings.FRONTEND_URL.rstrip('/')}/wallet"

        try:
            paystack_response = PaystackService.initialize_transaction(
                email=request.user.email,
                amount=amount,
                reference=reference,
                callback_url=callback_url,
            )
        except Exception:
            logger.error(
                "Paystack wallet funding initialization failed "
                "for reference %s.",
                reference,
            )

            return Response(
                {
                    "detail": (
                        "Unable to initialize payment right now. "
                        "Please try again."
                    ),
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if (
            not isinstance(paystack_response, dict)
            or paystack_response.get("status") is not True
        ):
            logger.warning(
                "Paystack wallet funding initialization was rejected "
                "for reference %s.",
                reference,
            )

            return Response(
                {
                    "detail": (
                        "Unable to initialize payment right now. "
                        "Please try again."
                    ),
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        data = paystack_response.get("data", {})

        payment = PaymentTransaction.objects.create(
            user=request.user,
            amount=amount,
            reference=reference,
            authorization_url=data.get("authorization_url"),
            status="pending",
            platform=platform,
        )

        return Response(
            PaymentTransactionSerializer(payment).data,
            status=status.HTTP_201_CREATED,
        )

class VerifyPaymentView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        reference = request.data.get("reference")

        if not reference:
            return Response(
                {"detail": "Reference is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            payment = PaymentTransaction.objects.get(
                reference=reference,
                user=request.user,
            )
        except PaymentTransaction.DoesNotExist:
            return Response(
                {"detail": "Payment not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if payment.status == "success":
            ensure_wallet_funding_transaction(
                payment,
                request.user,
            )

            with transaction.atomic():
                award_referral_bonus_if_eligible(
                    request.user
                )

            return Response(
                PaymentTransactionSerializer(
                    payment
                ).data
            )

        paystack_response = PaystackService.verify_transaction(reference)

        if not paystack_response.get("status"):
            PaymentTransaction.objects.filter(pk=payment.pk).exclude(status="success").update(recovery_status="unavailable")
            return Response(
                {
                    "detail": (
                        "Payment verification is "
                        "temporarily unavailable. "
                        "Please try again."
                    ),
                    "reference": payment.reference,
                    "payment_status": "unavailable",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        data = paystack_response.get("data")

        if not isinstance(data, dict):
            PaymentTransaction.objects.filter(pk=payment.pk).exclude(status="success").update(recovery_status="unknown")
            return Response(
                {
                    "detail": (
                        "Payment status could not be "
                        "confirmed. Please try again."
                    ),
                    "reference": payment.reference,
                    "payment_status": "unknown",
                },
                status=status.HTTP_202_ACCEPTED,
            )

        provider_reference = str(
            data.get("reference") or ""
        ).strip()

        if provider_reference != payment.reference:
            return Response(
                {
                    "detail": (
                        "Payment reference "
                        "verification failed."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        provider_status = str(
            data.get("status") or ""
        ).strip().lower()

        pending_statuses = {
            "ongoing",
            "pending",
            "processing",
            "queued",
        }

        if provider_status == "reversed":
            PaymentTransaction.objects.filter(pk=payment.pk).exclude(status="success").update(recovery_status="reversed")
            logger.warning(
                "Paystack reported reversed status "
                "for payment %s.",
                payment.reference,
            )

            return Response(
                {
                    "detail": (
                        "Payment requires review. "
                        "No wallet credit was applied."
                    ),
                    "reference": payment.reference,
                    "payment_status": "reversed",
                },
                status=status.HTTP_409_CONFLICT,
            )

        if provider_status in pending_statuses:
            PaymentTransaction.objects.filter(pk=payment.pk).exclude(status="success").update(recovery_status="pending")
            return Response(
                {
                    "detail": (
                        "Payment is still being "
                        "processed. Please try again."
                    ),
                    "reference": payment.reference,
                    "payment_status": "pending",
                },
                status=status.HTTP_202_ACCEPTED,
            )

        terminal_failure_statuses = {
            "failed",
            "abandoned",
        }

        if provider_status in terminal_failure_statuses:
            with transaction.atomic():
                payment = (
                    PaymentTransaction.objects
                    .select_for_update()
                    .get(
                        id=payment.id,
                        user=request.user,
                    )
                )

                # A webhook or another verification request
                # may have completed this payment while the
                # external Paystack request was in progress.
                if payment.status == "success":
                    ensure_wallet_funding_transaction(
                        payment,
                        request.user,
                    )

                    award_referral_bonus_if_eligible(
                        request.user
                    )

                    return Response(
                        PaymentTransactionSerializer(
                            payment
                        ).data,
                        status=status.HTTP_200_OK,
                    )

                payment.status = "failed"
                payment.recovery_status = provider_status
                payment.save(update_fields=["status", "recovery_status"])

            return Response(
                {
                    "detail": "Payment was not successful.",
                    "reference": payment.reference,
                    "payment_status": provider_status,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if provider_status != "success":
            PaymentTransaction.objects.filter(pk=payment.pk).exclude(status="success").update(recovery_status="unknown")
            logger.warning(
                "Paystack returned unknown payment "
                "status %r for payment %s.",
                provider_status,
                payment.reference,
            )

            return Response(
                {
                    "detail": (
                        "Payment status could not be "
                        "confirmed. Please try again."
                    ),
                    "reference": payment.reference,
                    "payment_status": "unknown",
                },
                status=status.HTTP_202_ACCEPTED,
            )

        provider_currency = str(
            data.get("currency") or ""
        ).strip().upper()

        if provider_currency != "NGN":
            return Response(
                {
                    "detail": (
                        "Payment currency "
                        "verification failed."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            paid_amount = (
                Decimal(str(data.get("amount")))
                / Decimal("100")
            )
        except (
            InvalidOperation,
            TypeError,
            ValueError,
        ):
            return Response(
                {
                    "detail": (
                        "Payment amount "
                        "verification failed."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not paid_amount.is_finite():
            return Response(
                {
                    "detail": (
                        "Payment amount "
                        "verification failed."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if paid_amount != payment.amount:
            return Response(
                {"detail": "Payment amount mismatch"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            payment = PaymentTransaction.objects.select_for_update().get(
                id=payment.id
            )

            if payment.status == "success":
                ensure_wallet_funding_transaction(
                    payment,
                    request.user,
                )

                award_referral_bonus_if_eligible(
                    request.user
                )

                return Response(
                    PaymentTransactionSerializer(payment).data
                )

            WalletService.credit_wallet(
                wallet=request.user.wallet,
                amount=payment.amount,
                reference=payment.reference,
                description="Wallet funding via Paystack",
            )

            ensure_wallet_funding_transaction(
                payment,
                request.user,
            )

            payment.status = "success"
            payment.verified_at = timezone.now()
            payment.recovery_status = "success"
            payment.save(update_fields=["status", "verified_at", "recovery_status"])

            NotificationService.create_notification(
                user=request.user,
                notification_type="wallet",
                title="Wallet Funded",
                message=f"Your wallet has been credited with ₦{payment.amount}.",
            )

            email_user = request.user
            email_amount = payment.amount

            transaction.on_commit(
                lambda: EmailNotificationService.send_wallet_funded(
                    user=email_user,
                    amount=email_amount,
                )
            )

            award_referral_bonus_if_eligible(
                request.user
            )

        return Response(PaymentTransactionSerializer(payment).data)

class MobilePaymentCallbackView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        reference = (
            request.query_params.get("reference")
            or request.query_params.get("trxref")
            or ""
        ).strip()

        if not reference:
            deep_link = "naijapaypointmobile://wallet-payment"
            return MobileAppRedirect(deep_link)

        query_string = urlencode(
            {"reference": reference}
        )

        deep_link = (
            "naijapaypointmobile://wallet-payment"
            f"?{query_string}"
        )

        return MobileAppRedirect(deep_link)

class PaystackWebhookView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    REFUND_EVENTS = {
        "refund.pending",
        "refund.processing",
        "refund.processed",
        "refund.failed",
    }

    PAYMENT_EVENTS = {
        "charge.success",
    }

    def post(self, request):
        raw_body = request.body
        received_signature = request.headers.get(
            "x-paystack-signature",
            "",
        )

        expected_signature = hmac.new(
            settings.PAYSTACK_SECRET_KEY.encode("utf-8"),
            raw_body,
            hashlib.sha512,
        ).hexdigest()

        if (
            not received_signature
            or not hmac.compare_digest(
                received_signature,
                expected_signature,
            )
        ):
            logger.warning(
                "Rejected Paystack webhook with invalid signature."
            )

            return Response(
                {"detail": "Invalid webhook signature."},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return Response(
                {"detail": "Invalid webhook payload."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        event = payload.get("event", "")
        event_data = payload.get("data") or {}

        # Acknowledge unrelated Paystack events without processing them.
        if event in self.PAYMENT_EVENTS:
            return self._handle_charge_success(
                event_data=event_data,
                payload=payload,
            )

        if event not in self.REFUND_EVENTS:
            return Response(
                {
                    "received": True,
                    "event": event,
                },
                status=status.HTTP_200_OK,
            )

        guest_transaction = self._find_guest_transaction(
            event_data
        )

        if guest_transaction is None:
            # Return 200 so Paystack does not repeatedly resend an event
            # that does not belong to a known guest transaction.
            logger.warning(
                "Refund webhook could not be matched. Event: %s",
                event,
            )

            return Response(
                {
                    "received": True,
                    "matched": False,
                    "event": event,
                },
                status=status.HTTP_200_OK,
            )

        with database_transaction.atomic():
            guest_transaction = (
                GuestTransaction.objects
                .select_for_update()
                .get(pk=guest_transaction.pk)
            )

            # A completed refund is terminal.
            # Delayed or duplicate events must not reverse it.
            if guest_transaction.status == "refunded":
                return Response(
                    {
                        "received": True,
                        "matched": True,
                        "event": event,
                        "reference": guest_transaction.reference,
                        "refund_status": guest_transaction.refund_status,
                    },
                    status=status.HTTP_200_OK,
                )

            refund_id = (
                event_data.get("id")
                or event_data.get("refund_id")
                or ""
            )

            if (
                isinstance(refund_id, bool)
                or not isinstance(refund_id, (str, int))
                or not str(refund_id).strip()
            ):
                logger.warning(
                    "Rejected Paystack refund webhook "
                    "with missing or invalid refund ID."
                )

                return Response(
                    {
                        "received": True,
                        "matched": False,
                        "detail": "Invalid refund reference.",
                    },
                    status=status.HTTP_200_OK,
                )

            # Only process refund events for transactions
            # with an authorized refund already in progress.
            if not (
                guest_transaction.status == "refund_pending"
                or (
                    guest_transaction.status == "refund_failed"
                    and event == "refund.processed"
                    and bool(guest_transaction.refund_reference)
                    and bool(guest_transaction.refund_amount)
                )
            ):
                logger.warning(
                    "Rejected refund webhook for unauthorized "
                    "transaction state: %s",
                    guest_transaction.reference,
                )

                return Response(
                    {
                        "received": True,
                        "matched": False,
                        "detail": "No active authorized refund.",
                    },
                    status=status.HTTP_200_OK,
                )

            # Reject refund events that do not match
            # the refund already linked to this transaction.
            if (
                guest_transaction.refund_reference
                and str(refund_id) != str(
                    guest_transaction.refund_reference
                )
            ):
                logger.warning(
                    "Rejected mismatched Paystack refund ID "
                    "for guest transaction %s",
                    guest_transaction.reference,
                )

                return Response(
                    {
                        "received": True,
                        "matched": False,
                        "detail": "Refund reference mismatch.",
                    },
                    status=status.HTTP_200_OK,
                )

            provider_refund_status = (
                event_data.get("status")
                or event.replace("refund.", "")
            )

            refund_amount_kobo = event_data.get("amount")

            # Require an authorized refund amount and
            # an exact matching amount from Paystack.
            expected_refund_amount = (
                guest_transaction.refund_amount
            )

            try:
                valid_amount = (
                    refund_amount_kobo is not None
                    and not isinstance(
                        refund_amount_kobo,
                        (bool, float),
                    )
                    and str(refund_amount_kobo).isdigit()
                    and expected_refund_amount is not None
                    and expected_refund_amount > 0
                    and Decimal(str(refund_amount_kobo))
                    == expected_refund_amount * Decimal("100")
                )
            except (ValueError, TypeError, InvalidOperation):
                valid_amount = False

            if not valid_amount:
                logger.warning(
                    "Rejected Paystack refund amount mismatch "
                    "for guest transaction %s",
                    guest_transaction.reference,
                )

                return Response(
                    {
                        "received": True,
                        "matched": False,
                        "detail": "Refund amount mismatch.",
                    },
                    status=status.HTTP_200_OK,
                )

            if refund_id:
                guest_transaction.refund_reference = str(
                    refund_id
                )

            guest_transaction.refund_status = str(
                provider_refund_status
            )

            # Store only the refund information required
            # for reconciliation. Never persist the full
            # Paystack webhook payload or customer details.
            guest_transaction.refund_response = {
                "event": str(event),
                "refund_reference": str(refund_id),
                "status": str(provider_refund_status),
                "amount_kobo": int(refund_amount_kobo),
            }

            metadata = guest_transaction.metadata or {}
            webhook_history = metadata.get(
                "refund_webhook_history",
                [],
            )

            webhook_history.append(
                {
                    "event": event,
                    "status": provider_refund_status,
                    "refund_reference": str(refund_id),
                    "received_at": timezone.now().isoformat(),
                }
            )

            guest_transaction.metadata = {
                **metadata,
                "refund_webhook_history": webhook_history[-20:],
            }

            if event == "refund.processed":
                guest_transaction.status = "refunded"
                guest_transaction.refund_status = "processed"
                guest_transaction.refunded_at = timezone.now()

            elif event == "refund.failed":
                guest_transaction.status = "refund_failed"
                guest_transaction.refund_status = "failed"

            elif event == "refund.processing":
                guest_transaction.status = "refund_pending"
                guest_transaction.refund_status = "processing"

            elif event == "refund.pending":
                guest_transaction.status = "refund_pending"
                guest_transaction.refund_status = "pending"

            guest_transaction.save(
                update_fields=[
                    "status",
                    "refund_reference",
                    "refund_amount",
                    "refund_status",
                    "refund_response",
                    "refunded_at",
                    "metadata",
                    "updated_at",
                ]
            )

        logger.info(
            "Processed Paystack refund webhook %s for %s",
            event,
            guest_transaction.reference,
        )

        return Response(
            {
                "received": True,
                "matched": True,
                "event": event,
                "reference": guest_transaction.reference,
                "refund_status": (
                    guest_transaction.refund_status
                ),
            },
            status=status.HTTP_200_OK,
        )

    @staticmethod
    def _handle_charge_success(
        *,
        event_data,
        payload,
    ):
        reference = str(
            event_data.get("reference") or ""
        ).strip()

        if not reference:
            logger.warning(
                "charge.success webhook missing reference."
            )

            return Response(
                {
                    "received": True,
                    "processed": False,
                    "reason": "missing_reference",
                },
                status=status.HTTP_200_OK,
            )

        try:
            payment = PaymentTransaction.objects.get(
                reference=reference
            )
        except PaymentTransaction.DoesNotExist:
            logger.info(
                "charge.success reference %s does not belong "
                "to a registered wallet payment.",
                reference,
            )

            return Response(
                {
                    "received": True,
                    "processed": False,
                    "reference": reference,
                    "reason": "payment_not_found",
                },
                status=status.HTTP_200_OK,
            )

        paystack_status = str(
            event_data.get("status") or ""
        ).lower()

        if paystack_status != "success":
            return Response(
                {
                    "received": True,
                    "processed": False,
                    "reference": reference,
                    "reason": "payment_not_successful",
                },
                status=status.HTTP_200_OK,
            )

        provider_currency = str(
            event_data.get("currency") or ""
        ).strip().upper()

        if provider_currency != "NGN":
            logger.warning(
                "Paystack currency mismatch for %s.",
                reference,
            )

            return Response(
                {
                    "received": True,
                    "processed": False,
                    "reference": reference,
                    "reason": "currency_mismatch",
                },
                status=status.HTTP_200_OK,
            )

        try:
            paid_amount = (
                Decimal(
                    str(event_data.get("amount") or "0")
                )
                / Decimal("100")
            )
        except Exception:
            logger.warning(
                "Invalid amount in charge.success for %s",
                reference,
            )

            return Response(
                {
                    "received": True,
                    "processed": False,
                    "reference": reference,
                    "reason": "invalid_amount",
                },
                status=status.HTTP_200_OK,
            )

        if not paid_amount.is_finite():
            logger.warning(
                "Paystack returned an invalid amount "
                "for %s.",
                reference,
            )

            return Response(
                {
                    "received": True,
                    "processed": False,
                    "reference": reference,
                    "reason": "invalid_amount",
                },
                status=status.HTTP_200_OK,
            )

        if paid_amount != payment.amount:
            logger.warning(
                "Paystack amount mismatch for %s. "
                "Expected %s, received %s.",
                reference,
                payment.amount,
                paid_amount,
            )

            return Response(
                {
                    "received": True,
                    "processed": False,
                    "reference": reference,
                    "reason": "amount_mismatch",
                },
                status=status.HTTP_200_OK,
            )

        with database_transaction.atomic():
            payment = (
                PaymentTransaction.objects
                .select_for_update()
                .select_related("user")
                .get(pk=payment.pk)
            )

            if payment.status == "success":
                ensure_wallet_funding_transaction(
                    payment,
                    payment.user,
                )

                award_referral_bonus_if_eligible(
                    payment.user
                )

                return Response(
                    {
                        "received": True,
                        "processed": True,
                        "already_processed": True,
                        "reference": reference,
                    },
                    status=status.HTTP_200_OK,
                )

            WalletService.credit_wallet(
                wallet=payment.user.wallet,
                amount=payment.amount,
                reference=payment.reference,
                description="Wallet funding via Paystack",
            )

            ensure_wallet_funding_transaction(
                payment,
                payment.user,
            )

            payment.status = "success"
            payment.verified_at = timezone.now()
            payment.recovery_status = "success"

            payment.save(
                update_fields=[
                    "status",
                    "verified_at",
                    "recovery_status",
                ]
            )

            NotificationService.create_notification(
                user=payment.user,
                notification_type="wallet",
                title="Wallet Funded",
                message=(
                    f"Your wallet has been credited with "
                    f"₦{payment.amount}."
                ),
                metadata={
                    "reference": payment.reference,
                    "amount": str(payment.amount),
                    "source": "paystack_webhook",
                },
            )

            email_user = payment.user
            email_amount = payment.amount
            email_reference = payment.reference

            def send_wallet_funded_email():
                try:
                    EmailNotificationService.send_wallet_funded(
                        user=email_user,
                        amount=email_amount,
                    )
                except Exception:
                    logger.exception(
                        "Wallet funded email failed for %s",
                        email_reference,
                    )

            database_transaction.on_commit(
                send_wallet_funded_email
            )

            award_referral_bonus_if_eligible(
                payment.user
            )

        logger.info(
            "Processed charge.success for wallet payment %s",
            reference,
        )

        return Response(
            {
                "received": True,
                "processed": True,
                "reference": reference,
            },
            status=status.HTTP_200_OK,
        )

    @staticmethod
    def _find_guest_transaction(event_data):
        """
        Paystack refund payloads can expose the original transaction
        reference in slightly different nested locations. Try the
        strongest identifiers first.
        """

        transaction_data = event_data.get("transaction") or {}

        if not isinstance(transaction_data, dict):
            transaction_data = {}

        candidate_payment_references = [
            transaction_data.get("reference"),
            event_data.get("transaction_reference"),
            event_data.get("reference"),
        ]

        for payment_reference in candidate_payment_references:
            if not payment_reference:
                continue

            guest_transaction = (
                GuestTransaction.objects
                .filter(
                    payment_reference=str(
                        payment_reference
                    )
                )
                .first()
            )

            if guest_transaction:
                return guest_transaction

            # In the current guest flow, the internal and Paystack
            # references are normally identical.
            guest_transaction = (
                GuestTransaction.objects
                .filter(
                    reference=str(payment_reference)
                )
                .first()
            )

            if guest_transaction:
                return guest_transaction

        refund_id = (
            event_data.get("id")
            or event_data.get("refund_id")
        )

        if refund_id:
            guest_transaction = (
                GuestTransaction.objects
                .filter(
                    refund_reference=str(refund_id)
                )
                .first()
            )

            if guest_transaction:
                return guest_transaction

        return None