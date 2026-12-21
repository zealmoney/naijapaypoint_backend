from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import PaymentTransaction
from .serializers import PaymentRecoverySerializer, RecoveryReferenceSerializer


class RecoveryPagination(PageNumberPagination):
    page_size = 50


def recovery_scope(user):
    # Include recent legacy records without claiming they originated on mobile.
    return PaymentTransaction.objects.filter(user=user).filter(
        Q(platform="mobile") | Q(platform="legacy", created_at__gte=timezone.now() - timedelta(days=30))
    )


def recovery_response(data, code=200):
    return Response(data, status=code, headers={"Cache-Control": "private, no-store"})


class PaymentRecoveryListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        records = recovery_scope(request.user).exclude(status="success").filter(
            recovery_deleted_at__isnull=True
        ).order_by("-created_at", "-pk")
        paginator = RecoveryPagination()
        page = paginator.paginate_queryset(records, request, view=self)
        response = paginator.get_paginated_response(PaymentRecoverySerializer(page, many=True).data)
        response["Cache-Control"] = "private, no-store"
        return response


class PaymentRecoveryDismissView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = RecoveryReferenceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            payment = recovery_scope(request.user).select_for_update().filter(
                reference=serializer.validated_data["reference"]
            ).first()
            if payment is None or payment.recovery_deleted_at is not None:
                return recovery_response({"detail": "Payment not found."}, 404)
            if payment.status != "failed" or payment.recovery_status not in ("failed", "abandoned"):
                return recovery_response({"detail": "Only confirmed failed or abandoned payments can be dismissed."}, 409)
            if payment.dismissed_at is None:
                payment.dismissed_at = timezone.now()
                payment.save(update_fields=["dismissed_at"])
            return recovery_response(PaymentRecoverySerializer(payment).data)


class PaymentRecoveryDeleteView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, reference):
        with transaction.atomic():
            payment = recovery_scope(request.user).select_for_update().filter(reference=reference).first()
            if payment is None:
                return recovery_response({"detail": "Payment not found."}, 404)
            if payment.recovery_deleted_at is not None:
                return recovery_response(None, 204)
            if (payment.dismissed_at is None or payment.status != "failed"
                    or payment.recovery_status not in ("failed", "abandoned")):
                return recovery_response({"detail": "Only dismissed, confirmed failed or abandoned payments can be deleted."}, 409)
            payment.recovery_deleted_at = timezone.now()
            payment.save(update_fields=["recovery_deleted_at"])
            return recovery_response(None, 204)
