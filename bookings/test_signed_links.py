"""Tests for SSR-1 signed reschedule/cancel link tokens."""
import datetime

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from bookings.models import Appointment, SignedLinkToken
from bookings.signed_links import (
    consume_token, hash_token, issue_token, revoke_token, verify_token,
)
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember

UTC = datetime.timezone.utc


class SignedLinkTestCase(TestCase):
    def setUp(self):
        salon = Salon.objects.create(name="Link Salon", timezone="UTC")
        staff = StaffMember.objects.create(
            salon=salon, display_name="Stylist One")
        client = Client.objects.create(
            salon=salon, first_name="Test", last_name="Guest")
        category = ServiceCategory.objects.create(salon=salon, name="Hair")
        service = Service.objects.create(
            category=category, name="Haircut", service_minutes=45)
        start = datetime.datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
        self.appointment = Appointment.objects.create(
            client=client, staff_member=staff, service=service,
            start=start, end=start + datetime.timedelta(minutes=45))
        self.other = Appointment.objects.create(
            client=client, staff_member=staff, service=service,
            start=start + datetime.timedelta(days=1),
            end=start + datetime.timedelta(days=1, minutes=45))


class IssueTests(SignedLinkTestCase):
    def test_issue_stores_hash_never_plaintext(self):
        record, raw = issue_token(self.appointment, "reschedule")
        self.assertEqual(record.token_hash, hash_token(raw))
        self.assertNotEqual(record.token_hash, raw)
        self.assertEqual(len(record.token_hash), 64)
        self.assertEqual(record.appointment, self.appointment)
        self.assertEqual(record.scope, "reschedule")
        self.assertTrue(record.is_usable)

    def test_default_expiry_is_72_hours(self):
        before = timezone.now()
        record, _ = issue_token(self.appointment, "cancel")
        delta = record.expires_at - before
        self.assertTrue(datetime.timedelta(hours=72) <= delta
                        < datetime.timedelta(hours=72, minutes=1))

    @override_settings(OPENSALON_SIGNED_LINK_TTL_HOURS=4)
    def test_ttl_configurable_via_setting_and_argument(self):
        record, _ = issue_token(self.appointment, "cancel")
        self.assertLess(record.expires_at - timezone.now(),
                        datetime.timedelta(hours=5))
        record2, _ = issue_token(
            self.appointment, "cancel", ttl=datetime.timedelta(hours=1))
        self.assertLess(record2.expires_at - timezone.now(),
                        datetime.timedelta(hours=2))

    def test_unknown_scope_rejected(self):
        with self.assertRaises(ValidationError):
            issue_token(self.appointment, "delete_everything")
        self.assertEqual(SignedLinkToken.objects.count(), 0)


class VerifyConsumeTests(SignedLinkTestCase):
    def test_verify_happy_path_writes_nothing(self):
        record, raw = issue_token(self.appointment, "reschedule")
        found = verify_token(raw, self.appointment, "reschedule")
        self.assertEqual(found.pk, record.pk)
        self.assertIsNone(found.used_at)

    def test_expired_token_rejected(self):
        record, raw = issue_token(
            self.appointment, "cancel", ttl=datetime.timedelta(hours=1))
        SignedLinkToken.objects.filter(pk=record.pk).update(
            expires_at=timezone.now() - datetime.timedelta(minutes=1))
        with self.assertRaises(ValidationError):
            verify_token(raw, self.appointment, "cancel")

    def test_wrong_scope_rejected(self):
        _, raw = issue_token(self.appointment, "reschedule")
        with self.assertRaises(ValidationError):
            verify_token(raw, self.appointment, "cancel")
        with self.assertRaises(ValidationError):
            consume_token(raw, self.appointment, "cancel")

    def test_wrong_appointment_rejected(self):
        _, raw = issue_token(self.appointment, "cancel")
        with self.assertRaises(ValidationError):
            verify_token(raw, self.other, "cancel")

    def test_unknown_token_rejected(self):
        with self.assertRaises(ValidationError):
            verify_token("not-a-real-token", self.appointment, "cancel")

    def test_consume_is_single_use(self):
        record, raw = issue_token(self.appointment, "cancel")
        consumed = consume_token(raw, self.appointment, "cancel")
        self.assertEqual(consumed.pk, record.pk)
        self.assertIsNotNone(consumed.used_at)
        with self.assertRaises(ValidationError):
            verify_token(raw, self.appointment, "cancel")
        with self.assertRaises(ValidationError):
            consume_token(raw, self.appointment, "cancel")

    def test_revoked_token_rejected_and_revoke_idempotent(self):
        record, raw = issue_token(self.appointment, "reschedule")
        revoke_token(record)
        self.assertIsNotNone(record.revoked_at)
        revoke_token(record)  # no error, no change of meaning
        with self.assertRaises(ValidationError):
            verify_token(raw, self.appointment, "reschedule")

    def test_used_token_cannot_be_revoked(self):
        record, raw = issue_token(self.appointment, "cancel")
        consume_token(raw, self.appointment, "cancel")
        record.refresh_from_db()
        with self.assertRaises(ValidationError):
            revoke_token(record)
