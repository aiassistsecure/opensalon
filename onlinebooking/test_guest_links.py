"""Tests for SSR-2 guest move/cancel via signed link."""
import datetime
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from bookings.models import Appointment, SignedLinkToken
from bookings.signed_links import issue_token, revoke_token
from checkout.models import DepositPolicy
from clients.models import Client
from onlinebooking.guest_links import (
    cancel_via_signed_link,
    reschedule_via_signed_link,
    validate_cancel_via_signed_link,
    validate_reschedule_via_signed_link,
)
from saloncore.models import (
    Resource, Salon, Service, ServiceCategory, ServiceResourceRequirement,
)
from team.models import RosterPattern, StaffMember

UTC = datetime.timezone.utc
DAY = datetime.date(2026, 12, 7)  # Monday


def at(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=UTC)


class GuestLinkBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Guest Salon", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Requested Stylist",
            online_bookable=True)
        self.other_staff = StaffMember.objects.create(
            salon=self.salon, display_name="Other Stylist",
            online_bookable=True)
        self.client = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Guest")
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=category, name="Haircut", service_minutes=45)
        for member in (self.staff, self.other_staff):
            RosterPattern.objects.create(
                staff_member=member, weekday=0,
                start_time=datetime.time(9, 0), end_time=datetime.time(17, 0))
        # Appointment far ahead: outside the default 24h cutoff.
        self.start = at(DAY, 10)
        self.appt = Appointment.objects.create(
            client=self.client, staff_member=self.staff,
            service=self.service, start=self.start,
            end=self.start + datetime.timedelta(minutes=45),
            origin=Appointment.Origin.ONLINE,
            deposit_due_amount=Decimal("10.00"),
            deposit_state=Appointment.DepositState.DUE)
        self.now = self.start - datetime.timedelta(days=3)

    def token(self, scope, appt=None):
        _, raw = issue_token(appt or self.appt, scope)
        return raw


class MoveTests(GuestLinkBase):
    def test_move_happy_path_keeps_stylist_and_deposit_consumes(self):
        raw = self.token("reschedule")
        moved = reschedule_via_signed_link(
            raw, self.appt, at(DAY, 13), now=self.now)
        self.assertEqual((moved.start, moved.end), (at(DAY, 13), at(DAY, 13, 45)))
        self.assertEqual(moved.staff_member, self.staff)
        self.assertEqual(moved.deposit_due_amount, Decimal("10.00"))
        self.assertEqual(moved.deposit_state, Appointment.DepositState.DUE)
        record = SignedLinkToken.objects.get(appointment=self.appt)
        self.assertIsNotNone(record.used_at)
        with self.assertRaises(ValidationError):  # single use
            reschedule_via_signed_link(raw, self.appt, at(DAY, 14), now=self.now)

    def test_move_overlapping_own_old_slot_allowed(self):
        raw = self.token("reschedule")
        moved = reschedule_via_signed_link(
            raw, self.appt, at(DAY, 10, 15), now=self.now)
        self.assertEqual(moved.start, at(DAY, 10, 15))

    def test_move_blocked_when_locked_stylist_busy_even_if_other_free(self):
        Appointment.objects.create(
            client=self.client, staff_member=self.staff,
            service=self.service, start=at(DAY, 13),
            end=at(DAY, 13, 45))
        raw = self.token("reschedule")
        with self.assertRaises(ValidationError):
            reschedule_via_signed_link(raw, self.appt, at(DAY, 13), now=self.now)
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.start, self.start)
        self.assertIsNone(
            SignedLinkToken.objects.get(appointment=self.appt).used_at)

    def test_move_unrostered_rejected_token_not_consumed(self):
        raw = self.token("reschedule")
        with self.assertRaises(ValidationError):
            reschedule_via_signed_link(raw, self.appt, at(DAY, 18), now=self.now)
        self.assertIsNone(
            SignedLinkToken.objects.get(appointment=self.appt).used_at)

    def test_move_blocked_by_resource_saturation(self):
        chair = Resource.objects.create(
            salon=self.salon, name="Chair 1", capacity=1)
        ServiceResourceRequirement.objects.create(
            service=self.service, resource=chair, quantity=1)
        Appointment.objects.create(
            client=self.client, staff_member=self.other_staff,
            service=self.service, start=at(DAY, 13),
            end=at(DAY, 13, 45))
        raw = self.token("reschedule")
        with self.assertRaises(ValidationError):
            reschedule_via_signed_link(raw, self.appt, at(DAY, 13), now=self.now)

    def test_validate_move_writes_nothing(self):
        raw = self.token("reschedule")
        end = validate_reschedule_via_signed_link(
            raw, self.appt, at(DAY, 13), now=self.now)
        self.assertEqual(end, at(DAY, 13, 45))
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.start, self.start)
        self.assertIsNone(
            SignedLinkToken.objects.get(appointment=self.appt).used_at)


class CutoffTests(GuestLinkBase):
    def test_inside_default_cutoff_move_and_cancel_rejected(self):
        soon = self.start - datetime.timedelta(hours=12)
        raw_move, raw_cancel = self.token("reschedule"), self.token("cancel")
        with self.assertRaises(ValidationError):
            reschedule_via_signed_link(raw_move, self.appt, at(DAY, 13), now=soon)
        with self.assertRaises(ValidationError):
            cancel_via_signed_link(raw_cancel, self.appt, now=soon)
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.status, Appointment.Status.BOOKED)
        self.assertEqual(
            SignedLinkToken.objects.filter(used_at__isnull=False).count(), 0)

    def test_salon_configured_window_respected(self):
        DepositPolicy.objects.create(
            salon=self.salon, kind=DepositPolicy.Kind.PERCENT,
            value=Decimal("25"), cancellation_fee=Decimal("5.00"),
            fee_within_hours=1)
        raw = self.token("cancel")
        # 12h before start is outside a 1-hour window: allowed.
        cancelled = cancel_via_signed_link(
            raw, self.appt, now=self.start - datetime.timedelta(hours=12))
        self.assertEqual(cancelled.status, Appointment.Status.CANCELLED)


class CancelTests(GuestLinkBase):
    def test_cancel_happy_path_consumes_and_keeps_deposit_record(self):
        raw = self.token("cancel")
        cancelled = cancel_via_signed_link(raw, self.appt, now=self.now)
        self.assertEqual(cancelled.status, Appointment.Status.CANCELLED)
        self.assertEqual(cancelled.deposit_due_amount, Decimal("10.00"))
        self.assertIsNotNone(
            SignedLinkToken.objects.get(appointment=self.appt).used_at)
        with self.assertRaises(ValidationError):
            cancel_via_signed_link(raw, self.appt, now=self.now)

    def test_validate_cancel_writes_nothing(self):
        raw = self.token("cancel")
        self.assertEqual(
            validate_cancel_via_signed_link(raw, self.appt, now=self.now),
            Appointment.Status.CANCELLED)
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.status, Appointment.Status.BOOKED)


class TokenRejectionTests(GuestLinkBase):
    def test_wrong_scope_rejected_both_ways(self):
        with self.assertRaises(ValidationError):
            cancel_via_signed_link(
                self.token("reschedule"), self.appt, now=self.now)
        with self.assertRaises(ValidationError):
            reschedule_via_signed_link(
                self.token("cancel"), self.appt, at(DAY, 13), now=self.now)

    def test_expired_revoked_unknown_wrong_appointment_rejected(self):
        record, raw = issue_token(self.appt, "cancel")
        SignedLinkToken.objects.filter(pk=record.pk).update(
            expires_at=timezone.now() - datetime.timedelta(minutes=1))
        with self.assertRaises(ValidationError):
            cancel_via_signed_link(raw, self.appt, now=self.now)
        record2, raw2 = issue_token(self.appt, "cancel")
        revoke_token(record2)
        with self.assertRaises(ValidationError):
            cancel_via_signed_link(raw2, self.appt, now=self.now)
        with self.assertRaises(ValidationError):
            cancel_via_signed_link("not-a-token", self.appt, now=self.now)
        other = Appointment.objects.create(
            client=self.client, staff_member=self.staff,
            service=self.service, start=at(DAY, 15),
            end=at(DAY, 15, 45))
        with self.assertRaises(ValidationError):
            cancel_via_signed_link(
                self.token("cancel", other), self.appt, now=self.now)

    def test_completed_appointment_cannot_move_or_cancel(self):
        self.appt.status = Appointment.Status.COMPLETED
        self.appt.save(update_fields=["status"])
        with self.assertRaises(ValidationError):
            cancel_via_signed_link(self.token("cancel"), self.appt, now=self.now)
        with self.assertRaises(ValidationError):
            reschedule_via_signed_link(
                self.token("reschedule"), self.appt, at(DAY, 13), now=self.now)
