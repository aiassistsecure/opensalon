"""W-1: the waitlist helpers — join validation and matching.

join_waitlist is salon-scoped on every axis and validated whole
before the write, mirroring the turn queue's join.
matching_entries answers the desk's question when a slot frees
up: who is waiting for this date (and, when asked, this
service)?
"""

import datetime

from django.test import TestCase
from django.utils import timezone

from bookings.models import WaitlistEntry
from bookings.waitlist import (
    WaitlistError, book_waitlist_entry, join_waitlist, matching_entries,
)
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember


class WaitlistJoinTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.other = Salon.objects.create(name="Other Salon", timezone="UTC")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=cat, name="Haircut", service_minutes=45)
        other_cat = ServiceCategory.objects.create(
            salon=self.other, name="Hair")
        self.other_service = Service.objects.create(
            category=other_cat, name="Other Cut", service_minutes=30)
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        self.other_staff = StaffMember.objects.create(
            salon=self.other, display_name="Outsider")
        self.day = timezone.now().date() + datetime.timedelta(days=2)

    def _join(self, **kw):
        kw.setdefault("guest_name", "Hopeful Guest")
        kw.setdefault("service", self.service)
        kw.setdefault("target_date", self.day)
        return join_waitlist(self.salon, **kw)

    def test_join_creates_waiting_entry(self):
        entry = self._join(phone="555-0100", preferred_staff=self.staff)
        self.assertEqual(entry.status, WaitlistEntry.Status.WAITING)
        self.assertEqual(entry.salon, self.salon)
        self.assertEqual(entry.preferred_staff, self.staff)
        self.assertEqual(entry.target_date, self.day)

    def test_blank_name_refused(self):
        with self.assertRaises(WaitlistError):
            self._join(guest_name="  ")
        self.assertEqual(WaitlistEntry.objects.count(), 0)

    def test_foreign_service_refused(self):
        with self.assertRaises(WaitlistError):
            self._join(service=self.other_service)

    def test_inactive_service_refused(self):
        self.service.active = False
        self.service.save()
        with self.assertRaises(WaitlistError):
            self._join()

    def test_foreign_staff_refused(self):
        with self.assertRaises(WaitlistError):
            self._join(preferred_staff=self.other_staff)

    def test_bad_phone_refused_but_blank_ok(self):
        with self.assertRaises(WaitlistError):
            self._join(phone="call me!")
        entry = self._join(phone="")
        self.assertEqual(entry.phone, "")

    def test_missing_date_refused(self):
        with self.assertRaises(WaitlistError):
            self._join(target_date=None)


class WaitlistMatchingTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.cut = Service.objects.create(
            category=cat, name="Haircut", service_minutes=45)
        self.color = Service.objects.create(
            category=cat, name="Colour", service_minutes=90)
        self.day = timezone.now().date() + datetime.timedelta(days=1)
        self.other_day = self.day + datetime.timedelta(days=1)

    def _entry(self, name, **kw):
        kw.setdefault("salon", self.salon)
        kw.setdefault("service", self.cut)
        kw.setdefault("target_date", self.day)
        return WaitlistEntry.objects.create(guest_name=name, **kw)

    def test_matches_waiting_for_date_in_arrival_order(self):
        self._entry("First")
        self._entry("Second")
        self._entry("Other Day", target_date=self.other_day)
        self._entry("Offered", status=WaitlistEntry.Status.OFFERED)
        self._entry("Gone", status=WaitlistEntry.Status.LEFT)
        names = [e.guest_name for e in matching_entries(self.salon, self.day)]
        self.assertEqual(names, ["First", "Second"])

    def test_service_filter(self):
        self._entry("Cut Guest", service=self.cut)
        self._entry("Colour Guest", service=self.color)
        names = [
            e.guest_name
            for e in matching_entries(self.salon, self.day, service=self.color)
        ]
        self.assertEqual(names, ["Colour Guest"])

    def test_book_entry_creates_appointment_and_flips_status(self):
        staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        entry = self._entry("Hopeful Guest", phone="555-0100")
        start = timezone.make_aware(
            datetime.datetime.combine(self.day, datetime.time(14, 0)))
        appt = book_waitlist_entry(entry, staff_member=staff, start=start)
        self.assertEqual(appt.staff_member, staff)
        self.assertEqual(appt.service, self.cut)
        self.assertEqual(appt.start, start)
        self.assertEqual(
            appt.end, start + datetime.timedelta(minutes=45))
        self.assertEqual(appt.client.phone, "555-0100")
        entry.refresh_from_db()
        self.assertEqual(entry.status, WaitlistEntry.Status.BOOKED)
        self.assertEqual(entry.appointment, appt)
        with self.assertRaises(WaitlistError):
            book_waitlist_entry(entry, staff_member=staff, start=start)
