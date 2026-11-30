"""Hostable online booking — the embed twin of the book page.

Pins: the embed route renders the SAME booking flow (same
view, same confirm write) with salon branding only and no app
furniture; framing headers are relaxed for the embed routes
alone while the hosted page keeps the app's default deny; a
booking confirmed through the frame commits a real
origin="online" appointment that shows in the day book's own
feed; the settings page hands the salon its hosted link and
the copy-paste iframe snippet.
"""
import datetime

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.daybook import blocks_for_day
from bookings.models import Appointment
from saloncore.models import Salon, Service, ServiceCategory
from team.models import RosterPattern, StaffMember


class HostableBookingTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(
            name="Brand Salon", timezone="UTC", currency="USD",
            tagline="Cuts and colour, done right",
            primary_color="#224466", accent_color="#b8860b",
        )
        category = ServiceCategory.objects.create(salon=self.salon, name="Cuts")
        self.service = Service.objects.create(
            category=category, name="Signature Cut", service_minutes=60
        )
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Dana Stylist"
        )
        self.tomorrow = timezone.now().date() + datetime.timedelta(days=1)
        RosterPattern.objects.create(
            staff_member=self.staff, weekday=self.tomorrow.weekday(),
            start_time=datetime.time(9, 0), end_time=datetime.time(12, 0),
        )

    def first_start(self):
        response = self.client.get(reverse("webui:book_availability"))
        self.assertEqual(response.status_code, 200)
        spans = response.json()["free"][self.tomorrow.isoformat()][
            str(self.staff.pk)
        ]
        return spans[0][0]

    def embed_post_data(self):
        return {
            "service": self.service.pk,
            "staff": self.staff.pk,
            "day": self.tomorrow.isoformat(),
            "time": self.first_start(),
            "first_name": "Guest",
            "last_name": "Frame",
            "phone": "555-0100",
            "email": "",
            "note": "",
        }

    def test_embed_page_is_chromeless_and_salon_branded(self):
        response = self.client.get(reverse("webui:book_embed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Brand Salon")
        self.assertContains(response, "Signature Cut")
        self.assertContains(response, "Cuts and colour, done right")
        # No app furniture: no sidebar nav, no platform brand.
        self.assertNotContains(response, "snav")
        self.assertNotContains(response, "sideToggle")
        self.assertNotContains(response, "OpenSalon")
        # The embed skin and the embed confirm target are on.
        self.assertContains(response, "book-embed")
        self.assertContains(response, reverse("webui:book_confirm_embed"))

    def test_embed_page_wears_the_salons_colours_hosted_does_not(self):
        embed = self.client.get(reverse("webui:book_embed"))
        self.assertContains(embed, "--brand-primary:#224466")
        self.assertContains(embed, "--brand-accent:#b8860b")
        hosted = self.client.get(reverse("webui:book"))
        self.assertNotContains(hosted, "--brand-primary")

    def test_framing_relaxed_on_embed_routes_only(self):
        embed = self.client.get(reverse("webui:book_embed"))
        self.assertNotIn("X-Frame-Options", embed)
        self.assertEqual(
            embed["Content-Security-Policy"], "frame-ancestors *"
        )
        hosted = self.client.get(reverse("webui:book"))
        self.assertEqual(hosted["X-Frame-Options"], "DENY")
        self.assertNotIn("Content-Security-Policy", hosted)

    def test_embed_booking_commits_to_the_day_book(self):
        response = self.client.post(
            reverse("webui:book_confirm_embed"), self.embed_post_data()
        )
        self.assertRedirects(
            response, reverse("webui:book_done_embed"),
            fetch_redirect_response=False,
        )
        appointment = Appointment.objects.get(origin="online")
        self.assertEqual(appointment.service, self.service)
        self.assertEqual(appointment.staff_member, self.staff)
        self.assertEqual(appointment.client.first_name, "Guest")
        # The day book's own feed carries the block.
        columns = blocks_for_day(self.salon, self.tomorrow)
        block_ids = [
            block.appointment_id
            for column in columns for block in column.blocks
        ]
        self.assertIn(appointment.pk, block_ids)
        # The in-frame confirmation renders, frameable.
        done = self.client.get(reverse("webui:book_done_embed"))
        self.assertEqual(done.status_code, 200)
        self.assertContains(done, "You're booked, Guest")
        self.assertNotIn("X-Frame-Options", done)

    def test_settings_page_hands_over_link_and_snippet(self):
        response = self.client.get(reverse("webui:settings"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Online booking")
        self.assertContains(response, reverse("webui:book"))
        self.assertContains(response, "&lt;iframe")
        self.assertContains(response, reverse("webui:book_embed"))
