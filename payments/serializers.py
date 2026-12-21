from rest_framework import serializers
from .models import PaymentTransaction


class InitializePaymentSerializer(serializers.Serializer):
    amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=100,
    )

    platform = serializers.ChoiceField(
        choices=["web", "mobile"],
        default="web",
        required=False,
    )

class PaymentTransactionSerializer(serializers.ModelSerializer):
    class Meta:
        model = PaymentTransaction
        fields = [
            "id",
            "amount",
            "reference",
            "authorization_url",
            "status",
            "provider",
            "created_at",
            "verified_at",
        ]

class PaymentRecoverySerializer(serializers.ModelSerializer):
    class Meta:
        model = PaymentTransaction
        fields = ("reference", "amount", "status", "platform", "recovery_status",
                  "created_at", "dismissed_at", "recovery_deleted_at")
        read_only_fields = fields


class RecoveryReferenceSerializer(serializers.Serializer):
    reference = serializers.CharField(max_length=255, trim_whitespace=False)
