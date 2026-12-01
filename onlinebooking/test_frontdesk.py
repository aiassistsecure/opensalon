"""Tests for AFD-1 front-desk seams (ADR 0008): delegation only."""
import datetime
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from bookings.models import Appointment
from clients.models import Client
from onlinebooking.frontdesk import (
    FrontDeskDisabled, FrontDeskPolicy, HandoffRequest, LocalFrontDesk,
    message_permitted,
)
from saloncore.models import Salon, Service, ServiceCategory
from team.models import RosterPattern, StaffMember

UTC = datetime.timezone.utc
DAY = datetime.date(2026, 12, 7)  # Monday


def at(day, hour):
    return datetime.datetime.combine(day, datetime.time(hour), tzinfo=UTC)


class FrontDeskBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Front Salon", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist", online_bookable=True)
        self.client = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Guest",
            sms_opt_in=True)
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=category, name="Haircut", service_minutes=45)
        RosterPattern.objects.create(
            staff_member=self.staff, weekday=0,
            start_time=datetime.time(9, 0), end_time=datetime.time(17, 0))
        self.desk = LocalFrontDesk(FrontDeskPolicy(enabled=True))


class DelegationTests(FrontDeskBase):
    def test_availability_delegates_to_bookable_slots(self):
        sentinel = object()
        with mock.patch(
            "onlinebooking.frontdesk.bookable_slots",
            return_value=sentinel,
        ) as fn:
            result = self.desk.availability(self.salon, self.service, DAY)
        self.assertIs(result, sentinel)
        fn.assert_called_once_with(self.salon, self.service, DAY)

    def test_book_delegates_to_create_online_booking(self):
        sentinel = object()
        start = at(DAY, 10)
        with mock.patch(
            "onlinebooking.frontdesk.create_online_booking",
            return_value=sentinel,
        ) as fn:
            result = self.desk.book(
                client=self.client, staff_member=self.staff,
                service=self.service, start=start)
        self.assertIs(result, sentinel)
        fn.assert_called_once_with(
            client=self.client, staff_member=self.staff,
            service=self.service, start=start, end=None, note="",
            note_author="")

    def test_branding_delegates_and_is_salon_branded(self):
        payload = self.desk.branding(self.salon)
        self.assertEqual(payload["salon_name"], "Front Salon")

    def test_real_booking_through_seam_is_ordinary_online_appointment(self):
        appt = self.desk.book(
            client=self.client, staff_member=self.staff,
            service=self.service, start=at(DAY, 10))
        self.assertEqual(appt.origin, Appointment.Origin.ONLINE)
        self.assertEqual(Appointment.objects.count(), 1)


class KillSwitchTests(FrontDeskBase):
    def test_disabled_by_default_blocks_and_creates_nothing(self):
        desk = LocalFrontDesk()  # default policy: disabled
        with self.assertRaises(FrontDeskDisabled):
            desk.availability(self.salon, self.service, DAY)
        with self.assertRaises(FrontDeskDisabled):
            desk.book(client=self.client, staff_member=self.staff,
                      service=self.service, start=at(DAY, 10))
        with self.assertRaises(FrontDeskDisabled):
            desk.branding(self.salon)
        self.assertEqual(Appointment.objects.count(), 0)

    def test_handoff_works_while_disabled_and_creates_nothing(self):
        desk = LocalFrontDesk()
        req = desk.handoff(self.salon, reason="guest asked for a human",
                           client=self.client)
        self.assertIsInstance(req, HandoffRequest)
        self.assertEqual((req.salon_id, req.client_id),
                         (self.salon.pk, self.client.pk))
        self.assertEqual(Appointment.objects.count(), 0)


class ConsentTests(FrontDeskBase):
    def test_opt_in_channels_are_independent(self):
        self.assertTrue(message_permitted(self.client, "sms"))
        self.assertFalse(message_permitted(self.client, "email"))

    def test_unknown_channel_and_inactive_client_fail_closed(self):
        self.assertFalse(message_permitted(self.client, "pigeon"))
        self.client.active = False
        self.assertFalse(message_permitted(self.client, "sms"))

    def test_desk_consent_check_uses_same_rule(self):
        self.assertTrue(self.desk.message_permitted(self.client, "sms"))
        self.assertFalse(self.desk.message_permitted(self.client, "email"))
