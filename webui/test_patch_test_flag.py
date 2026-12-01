"""DF-2 webui tests: desk surface shows the advisory flag."""
from datetime import date, datetime, time, timedelta, timezone as dt_tz

from django.test import TestCase
from django.urls import reverse

from bookings.models import Appointment
from clients.models import Client as SalonClient
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember


class PatchTestDeskTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Desk Salon")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Colour")
        self.colour = Service.objects.create(
            category=cat, name="Full Colour", service_minutes=60,
            requires_patch_test=True)
        self.guest = SalonClient.objects.create(
            salon=self.salon, first_name="Ada", last_name="Example")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Sam Stylist")
        day = date.today()
        start = datetime.combine(day, time(10, 0), tzinfo=dt_tz.utc)
        self.appt = Appointment.objects.create(
            client=self.guest, staff_member=self.staff,
            service=self.colour, start=start,
            end=start + timedelta(hours=1))

    def test_daybook_shows_patch_test_flag(self):
        resp = self.client.get(reverse("webui:daybook"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Patch test")
