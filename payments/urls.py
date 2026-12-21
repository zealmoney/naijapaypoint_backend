from django.urls import path
from .views import (
    InitializePaymentView,
    PaystackWebhookView,
    VerifyPaymentView,
    MobilePaymentCallbackView,
)

from .recovery_views import (
    PaymentRecoveryListView, PaymentRecoveryDismissView, PaymentRecoveryDeleteView,
)

urlpatterns = [
    path("recovery/", PaymentRecoveryListView.as_view(), name="payment_recovery"),
    path("recovery/dismiss/", PaymentRecoveryDismissView.as_view(), name="payment_recovery_dismiss"),
    path("recovery/<str:reference>/", PaymentRecoveryDeleteView.as_view(), name="payment_recovery_delete"),
    path(
        "initialize/",
        InitializePaymentView.as_view(),
        name="initialize_payment",
    ),
    path(
        "verify/",
        VerifyPaymentView.as_view(),
        name="verify_payment",
    ),
    path(
        "webhook/",
        PaystackWebhookView.as_view(),
        name="paystack_webhook",
    ),
    path(
        "mobile-callback/",
        MobilePaymentCallbackView.as_view(),
        name="mobile-payment-callback",
    ),
]
