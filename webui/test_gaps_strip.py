"""GB-3: the day book gaps strip.

The strip is fed only by bookings.gaps.find_gaps (GB-1) over real
roster/appointment rows: it shows today's and tomorrow's holes per
stylist with the service's estimated value, and an honest empty
state when the book has no holes.
"""

import datetime
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from clients.models import Client
from saloncore.models import (
    Salon, Service, ServiceCategory, ServicePrice, StaffLevel,
)
from team.models import RosterPattern, StaffMember

UTC = datetime.timezone.utc


def at(day, hour, minute=0):
    return datetime.datetime.combine(
        day, datetime.time(hour, minute), tzinfo=UTC)


class GapsStripTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.level = StaffLevel.objects.create(salon=self.salon, name="Level 1")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One",
            staff_level=self.level)
        self.guest = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Example")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=cat, name="Haircut", service_minutes=60)
        ServicePrice.objects.create(
            service=self.service, staff_level=self.level,
            amount=Decimal("60.00"))
        self.today = timezone.now().astimezone(UTC).date()
        self.tomorrow = self.today + datetime.timedelta(days=1)

    def _pattern(self, day):
        return RosterPattern.objects.create(
            staff_member=self.staff, weekday=day.weekday(),
            start_time=datetime.time(9, 0), end_time=datetime.time(17, 0))

    def _appt(self, day, start_h, end_h):
        return Appointment.objects.create(
            client=self.guest, staff_member=self.staff,
            service=self.service, start=at(day, start_h), end=at(day, end_h))

    def _get(self):
        return self.client.get(reverse("webui:daybook"))

    def test_strip_renders_gap_with_estimated_value(self):
        self._pattern(self.today)
        self._appt(self.today, 9, 10)  # $60/60min -> $1/min day rate
        resp = self._get()
        self.assertContains(resp, "OPEN GAPS")
        self.assertContains(resp, "Stylist One")
        self.assertContains(resp, "10 AM – 5 PM")
        self.assertContains(resp, "7h open")
        self.assertContains(resp, "est. $420")
        strip = resp.context["gaps_strip"]
        self.assertTrue(strip["has_gaps"])
        row = strip["days"][0]["rows"][0]
        self.assertEqual(row["duration_minutes"], 420)
        self.assertEqual(row["estimated_value"], Decimal("420.00"))

    def test_strip_includes_tomorrow(self):
        self._pattern(self.tomorrow)  # no appointments tomorrow
        resp = self._get()
        self.assertContains(resp, "Tomorrow")
        self.assertContains(resp, "9 AM – 5 PM")
        # Empty day priced from the price book: 480 min at $1/min.
        self.assertContains(resp, "est. $480")
        strip = resp.context["gaps_strip"]
        self.assertEqual(strip["days"][0]["rows"], [])
        self.assertEqual(len(strip["days"][1]["rows"]), 1)
        self.assertEqual(strip["days"][1]["date"], self.tomorrow)

    def test_strip_empty_state_when_no_gaps(self):
        for day in (self.today, self.tomorrow):
            self._pattern(day)
            self._appt(day, 9, 13)
            self._appt(day, 13, 17)
        resp = self._get()
        self.assertContains(resp, "OPEN GAPS")
        self.assertContains(
            resp, "No gaps in the book — today and tomorrow are fully booked.")
        self.assertNotContains(resp, "gap-row")
        strip = resp.context["gaps_strip"]
        self.assertFalse(strip["has_gaps"])
        self.assertEqual(strip["total_count"], 0)
