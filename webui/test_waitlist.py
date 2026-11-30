"""W-1: the waitlist surfaces — the public join page and the
day-book panel the desk works from.

The join page is salon-branded and lands on
bookings.waitlist.join_waitlist. The panel lists the viewed
day's still-active entries for the book's own salon only; its
Book action creates a real appointment in the day book data.
"""

import datetime

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.daybook import blocks_for_day
from bookings.models import Appointment, WaitlistEntry
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember


class WaitlistJoinPageTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=cat, name="Haircut", service_minutes=45)
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        self.day = timezone.now().date() + datetime.timedelta(days=3)

    def test_join_page_renders(self):
        resp = self.client.get(reverse("webui:waitlist_join"))
        self.assertContains(resp, "Join the waitlist")
        self.assertContains(resp, "Haircut")

    def test_join_post_creates_entry_and_confirms(self):
        resp = self.client.post(reverse("webui:waitlist_join"), {
            "guest_name": "Hopeful Guest",
            "phone": "555-0100",
            "service": str(self.service.pk),
            "preferred_staff": str(self.staff.pk),
            "target_date": self.day.isoformat(),
        })
        self.assertRedirects(resp, reverse("webui:waitlist_join_done"))
        entry = WaitlistEntry.objects.get()
        self.assertEqual(entry.guest_name, "Hopeful Guest")
        self.assertEqual(entry.preferred_staff, self.staff)
        self.assertEqual(entry.target_date, self.day)
        done = self.client.get(reverse("webui:waitlist_join_done"))
        self.assertContains(done, "You're on the list, Hopeful Guest")

    def test_join_post_bad_phone_rerenders_with_error(self):
        resp = self.client.post(reverse("webui:waitlist_join"), {
            "guest_name": "Hopeful Guest",
            "phone": "call me!",
            "service": str(self.service.pk),
            "target_date": self.day.isoformat(),
        })
        self.assertContains(resp, "Enter a valid phone number")
        self.assertEqual(WaitlistEntry.objects.count(), 0)


class WaitlistPanelTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.other = Salon.objects.create(name="Other Salon", timezone="UTC")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=cat, name="Haircut", service_minutes=45)
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        self.today = timezone.now().date()

    def _entry(self, name="Hopeful Guest", **kw):
        kw.setdefault("salon", self.salon)
        kw.setdefault("service", self.service)
        kw.setdefault("target_date", self.today)
        return WaitlistEntry.objects.create(guest_name=name, **kw)

    def _action(self, entry, **data):
        return self.client.post(
            reverse("webui:daybook_waitlist_action", args=[entry.pk]), data)

    def test_panel_lists_todays_entries_only(self):
        self._entry("Today Guest")
        self._entry("Future Guest",
                    target_date=self.today + datetime.timedelta(days=1))
        self._entry("Other Salon Guest", salon=self.other)
        self._entry("Booked Guest", status=WaitlistEntry.Status.BOOKED)
        resp = self.client.get(reverse("webui:daybook"))
        self.assertContains(resp, "WAITLIST")
        self.assertContains(resp, "Today Guest")
        self.assertNotContains(resp, "Future Guest")
        self.assertNotContains(resp, "Other Salon Guest")
        self.assertNotContains(resp, "Booked Guest")

    def test_panel_follows_the_viewed_day(self):
        day = self.today + datetime.timedelta(days=2)
        self._entry("Thursday Guest", target_date=day)
        resp = self.client.get(
            reverse("webui:daybook"), {"date": day.isoformat()})
        self.assertContains(resp, "Thursday Guest")

    def test_offer_and_leave_actions(self):
        entry = self._entry()
        self._action(entry, action="offer")
        entry.refresh_from_db()
        self.assertEqual(entry.status, WaitlistEntry.Status.OFFERED)
        self._action(entry, action="leave")
        entry.refresh_from_db()
        self.assertEqual(entry.status, WaitlistEntry.Status.LEFT)

    def test_book_action_creates_day_book_appointment(self):
        entry = self._entry(phone="555-0100", preferred_staff=self.staff)
        resp = self._action(
            entry, action="book", staff=str(self.staff.pk), time="14:00")
        self.assertEqual(resp.status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.status, WaitlistEntry.Status.BOOKED)
        appt = Appointment.objects.get()
        self.assertEqual(appt.pk, entry.appointment_id)
        self.assertEqual(appt.staff_member, self.staff)
        self.assertEqual(appt.service, self.service)
        self.assertEqual(appt.start.date(), self.today)
        self.assertEqual(appt.start.hour, 14)
        columns = blocks_for_day(self.salon, self.today)
        booked_ids = [
            block.appointment_id
            for column in columns for block in column.blocks
        ]
        self.assertIn(appt.pk, booked_ids)

    def test_cross_salon_entry_is_404(self):
        entry = self._entry(salon=self.other)
        resp = self._action(entry, action="leave")
        self.assertEqual(resp.status_code, 404)
        entry.refresh_from_db()
        self.assertEqual(entry.status, WaitlistEntry.Status.WAITING)
