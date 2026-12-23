"""Regression tests for KYC draft updates and fresh submissions."""
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from .models import KYCVerification
from .serializers import KYCUpdateSerializer
from .services import KYCService
from .views import KYCUpdateView


class KYCDataIntegrityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            username="kyc_integrity_test",
            email="kyc-integrity@example.invalid",
            password="SyntheticTestPassword123!",
        )
        cls.verification = KYCVerification.objects.create(
            user=cls.user,
            status=KYCVerification.Status.DRAFT,
            first_name="Synthetic",
            middle_name="Test",
            last_name="Customer",
            date_of_birth=timezone.now().date() - timedelta(days=9000),
            nationality="Nigerian",
            residential_address="Test address",
            document_type=KYCVerification.DocumentType.DRIVERS_LICENSE,
            document_number="TEST-DOC-1234",
            document_number_last4="1234",
            identity_verification_method=KYCVerification.IdentityVerificationMethod.BVN,
            identity_verification_value="12345678901",
            identity_verification_last4="8901",
            document_front="kyc/documents/front/test-old.jpg",
            document_back="kyc/documents/back/test-old.jpg",
            selfie="kyc/selfies/test-old.jpg",
            metadata={"review_history": [{"action": "rejected"}]},
        )

    def setUp(self):
        self.verification.refresh_from_db()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        media = override_settings(
            MEDIA_ROOT=directory.name,
            STORAGES={
                "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            },
        )
        media.enable()
        self.addCleanup(media.disable)

    def _update(self, **data):
        serializer = KYCUpdateSerializer(self.verification, data=data, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        self.verification.refresh_from_db()
        return self.verification

    def _invalid_update(self, field, **data):
        serializer = KYCUpdateSerializer(self.verification, data=data, partial=True)
        self.assertFalse(serializer.is_valid())
        self.assertIn(field, serializer.errors)
        self.verification.refresh_from_db()

    @staticmethod
    def _image(name):
        image = BytesIO()
        Image.new("RGB", (20, 20)).save(image, format="JPEG")
        return SimpleUploadedFile(name, image.getvalue(), content_type="image/jpeg")

    def _seed_automated_results(self):
        p = self.verification
        p.verification_provider = "dojah"
        p.provider_reference = "NPP-KYC-OLD"
        p.automated_verification_status = KYCVerification.AutomatedVerificationStatus.PASSED
        p.identity_match_passed = True
        p.document_authentic = True
        p.face_match_passed = True
        p.liveness_passed = True
        p.face_match_score = Decimal("99.000")
        p.provider_response = {"verification": True}
        p.automated_verified_at = timezone.now()
        p.automated_verification_error = "Old test state"
        p.save()

    def _assert_results_reset(self):
        p = self.verification
        self.assertEqual(p.verification_provider, "")
        self.assertEqual(p.provider_reference, "")
        self.assertEqual(p.automated_verification_status, "not_started")
        self.assertIsNone(p.identity_match_passed)
        self.assertIsNone(p.document_authentic)
        self.assertIsNone(p.face_match_passed)
        self.assertIsNone(p.liveness_passed)
        self.assertIsNone(p.face_match_score)
        self.assertEqual(p.provider_response, {})
        self.assertIsNone(p.automated_verified_at)
        self.assertEqual(p.automated_verification_error, "")
        self.assertEqual(p.metadata["review_history"], [{"action": "rejected"}])

    def test_future_birth_date_patch_is_rejected_without_mutating_draft(self):
        before = self.verification.date_of_birth
        future = timezone.now().date() + timedelta(days=2)
        self._invalid_update(
            "date_of_birth", date_of_birth=future.isoformat(), first_name="Changed"
        )
        self.assertEqual(self.verification.date_of_birth, before)
        self.assertEqual(self.verification.first_name, "Synthetic")

    def test_valid_birth_date_patch_is_accepted(self):
        date = timezone.now().date() - timedelta(days=10000)
        self._update(date_of_birth=date.isoformat())
        self.assertEqual(self.verification.date_of_birth, date)

    def test_legacy_future_birth_date_blocks_submission(self):
        self.verification.date_of_birth = timezone.now().date() + timedelta(days=2)
        self.verification.save(update_fields=["date_of_birth"])
        with self.assertRaises(ValidationError) as context:
            KYCService.submit_verification(self.user)
        self.assertIn("date_of_birth", context.exception.detail["fields"])
        self.verification.refresh_from_db()
        self.assertEqual(self.verification.status, "draft")

    def test_document_type_change_clears_number_last4_and_both_sides(self):
        p = self._update(document_type="international_passport")
        self.assertEqual(p.document_number, "")
        self.assertEqual(p.document_number_last4, "")
        self.assertFalse(p.document_front)
        self.assertFalse(p.document_back)
        self.assertEqual(p.selfie.name, "kyc/selfies/test-old.jpg")
        self.assertEqual(p.first_name, "Synthetic")
        self.assertEqual(p.identity_verification_value, "12345678901")
        missing = KYCService.get_missing_submission_fields(p)
        self.assertIn("document_number", missing)
        self.assertIn("document_front", missing)
        self.assertNotIn("document_back", missing)

    def test_document_type_change_accepts_multipart_replacements(self):
        request = APIRequestFactory().patch(
            "/api/kyc/update/",
            {
                "document_type": "voters_card",
                "document_number": "TEST-DOC-9999",
                "document_front": self._image("test-new-front.jpg"),
                "document_back": self._image("test-new-back.jpg"),
            },
            format="multipart",
        )
        force_authenticate(request, user=self.user)
        response = KYCUpdateView.as_view()(request)
        self.assertEqual(response.status_code, 200, response.data)
        self.verification.refresh_from_db()
        p = self.verification
        self.assertEqual(p.document_type, "voters_card")
        self.assertEqual(p.document_number, "TEST-DOC-9999")
        self.assertEqual(p.document_number_last4, "")
        self.assertTrue(p.document_front.name.endswith("test-new-front.jpg"))
        self.assertTrue(p.document_back.name.endswith("test-new-back.jpg"))
        self.assertEqual(p.selfie.name, "kyc/selfies/test-old.jpg")
        self.assertNotIn("document_number", response.data["verification"])
        self.assertNotIn("identity_verification_value", response.data["verification"])

    def test_partial_document_replacement_does_not_reuse_old_back(self):
        p = self._update(
            document_type="voters_card",
            document_number="TEST-DOC-9999",
            document_front=self._image("test-new-front.jpg"),
        )
        self.assertTrue(p.document_front)
        self.assertFalse(p.document_back)
        self.assertIn("document_back", KYCService.get_missing_submission_fields(p))
        with self.assertRaises(ValidationError):
            KYCService.submit_verification(self.user)

    def test_stale_document_number_cannot_be_copied_to_new_type(self):
        self._invalid_update(
            "document_number",
            document_type="international_passport",
            document_number="TEST-DOC-1234",
        )
        self.assertEqual(self.verification.document_type, "drivers_license")
        self.assertEqual(self.verification.document_number, "TEST-DOC-1234")

    def test_identity_method_change_without_value_clears_old_identity(self):
        p = self._update(identity_verification_method="phone_number")
        self.assertEqual(p.identity_verification_value, "")
        self.assertEqual(p.identity_verification_last4, "")
        self.assertIn("identity_verification_value", KYCService.get_missing_submission_fields(p))
        self.assertEqual(p.document_number, "TEST-DOC-1234")

    def test_identity_method_change_with_valid_replacement_normalizes_phone(self):
        p = self._update(
            identity_verification_method="phone_number",
            identity_verification_value="+234 (800) 000-0000",
        )
        self.assertEqual(p.identity_verification_value, "+2348000000000")
        self.assertEqual(p.identity_verification_last4, "")
        self.assertNotIn("identity_verification_value", KYCService.get_missing_submission_fields(p))

    def test_identity_method_change_rejects_copied_previous_value(self):
        self._invalid_update(
            "identity_verification_value",
            identity_verification_method="phone_number",
            identity_verification_value="12345678901",
        )
        self.assertEqual(self.verification.identity_verification_method, "bvn")
        self.assertEqual(self.verification.identity_verification_value, "12345678901")

    def test_invalid_identity_replacement_is_atomic(self):
        self._seed_automated_results()
        self._invalid_update(
            "identity_verification_value",
            identity_verification_method="phone_number",
            identity_verification_value="123",
            document_type="international_passport",
        )
        p = self.verification
        self.assertEqual(p.identity_verification_method, "bvn")
        self.assertEqual(p.document_type, "drivers_license")
        self.assertEqual(p.automated_verification_status, "passed")

    def test_partial_edits_and_blank_fields_preserve_saved_identifiers(self):
        p = self._update(first_name="Updated")
        self.assertEqual(p.document_number, "TEST-DOC-1234")
        self.assertEqual(p.document_number_last4, "1234")
        self.assertEqual(p.identity_verification_value, "12345678901")
        self.assertEqual(p.identity_verification_last4, "8901")
        self.assertTrue(p.document_front)
        self.assertTrue(p.document_back)
        p = self._update(
            residential_address="Updated address",
            document_number="",
            identity_verification_value="",
        )
        self.assertEqual(p.document_number, "TEST-DOC-1234")
        self.assertEqual(p.identity_verification_value, "12345678901")

    def test_empty_placeholders_preserve_masked_only_fields_but_not_completion(self):
        p = self.verification
        p.status = KYCVerification.Status.REJECTED
        p.document_number = ""
        p.identity_verification_value = ""
        p.save()
        p = self._update(
            first_name="Updated",
            document_number="",
            identity_verification_value="",
        )
        self.assertEqual(p.status, "draft")
        self.assertEqual(p.document_number_last4, "1234")
        self.assertEqual(p.identity_verification_last4, "8901")
        self.assertEqual(p.document_number, "")
        self.assertEqual(p.identity_verification_value, "")
        missing = KYCService.get_missing_submission_fields(p)
        self.assertIn("document_number", missing)
        self.assertIn("identity_verification_value", missing)
        with self.assertRaises(ValidationError):
            KYCService.submit_verification(self.user)

    def test_method_and_type_changes_clear_masked_only_values(self):
        p = self.verification
        p.document_number = ""
        p.identity_verification_value = ""
        p.save()
        p = self._update(
            document_type="national_id",
            identity_verification_method="phone_number",
        )
        self.assertEqual(p.document_number_last4, "")
        self.assertEqual(p.identity_verification_last4, "")
        self.assertFalse(p.document_front)
        self.assertFalse(p.document_back)

    def test_masked_placeholders_are_rejected(self):
        for field in ("document_number", "identity_verification_value"):
            for masked in ("*******1234", "••••1234", "…1234"):
                with self.subTest(field=field, masked=masked):
                    self._invalid_update(field, **{field: masked})
        self.assertEqual(self.verification.document_number, "TEST-DOC-1234")
        self.assertEqual(self.verification.identity_verification_value, "12345678901")

    def test_identity_value_requires_a_valid_method_and_ascii_digits(self):
        self._invalid_update(
            "identity_verification_value",
            identity_verification_method="",
            identity_verification_value="12345678901",
        )
        self._invalid_update("identity_verification_value", identity_verification_value="１２３４５６７８９０１")

    def test_legacy_masked_and_malformed_identifiers_block_submission(self):
        p = self.verification
        p.document_number = "*******1234"
        p.identity_verification_value = "123"
        p.save()
        with self.assertRaises(ValidationError) as context:
            KYCService.submit_verification(self.user)
        fields = context.exception.detail["fields"]
        self.assertIn("document_number", fields)
        self.assertIn("identity_verification_value", fields)
        p.refresh_from_db()
        self.assertEqual(p.status, "draft")

    def test_changed_kyc_input_resets_all_previous_provider_results(self):
        self._seed_automated_results()
        self._update(last_name="Changed")
        self._assert_results_reset()

    def test_noop_patch_preserves_results_on_draft(self):
        self._seed_automated_results()
        self._update(first_name="Synthetic", document_number="", identity_verification_value="")
        self.assertEqual(self.verification.automated_verification_status, "passed")
        self.assertEqual(self.verification.provider_reference, "NPP-KYC-OLD")

    def test_rejected_draft_reopened_resets_results_without_erasing_history(self):
        self._seed_automated_results()
        self.verification.status = "rejected"
        self.verification.save(update_fields=["status"])
        self._update(first_name="Synthetic")
        self.assertEqual(self.verification.status, "draft")
        self._assert_results_reset()

    def test_fresh_submission_resets_results_and_preserves_history(self):
        self._seed_automated_results()
        KYCService.submit_verification(self.user)
        self.verification.refresh_from_db()
        self.assertEqual(self.verification.status, "submitted")
        self.assertEqual(self.verification.document_number, "TEST-DOC-1234")
        self.assertEqual(self.verification.identity_verification_value, "12345678901")
        self.assertEqual(len(self.verification.metadata["submission_history"]), 1)
        self._assert_results_reset()

    def test_explicit_image_removal_does_not_remove_unrelated_images(self):
        p = self._update(document_front=None)
        self.assertFalse(p.document_front)
        self.assertTrue(p.document_back)
        self.assertTrue(p.selfie)
        self.assertIn("document_front", KYCService.get_missing_submission_fields(p))
