"""PT-2: online booking slots honour processing windows.

Same scenario as the bookings-door tests, exercised through
``onlinebooking.slots.available_slots``: the existing colour
appointment 10:00-12:00 blocks 10:00-10:30 (apply) and
11:30-12:00 (finish); its process window 10:30-11:30 is open
for another booking's blocking segments.
"""
import datetime

from django.test import TestCase

from bookings.models import Appointment
from clients.models import Client
from onlinebooking.slots import available_slots
from saloncore.models import Salon, Service, ServiceCategory
from team.models import RosterPattern, StaffMember

MONDAY = datetime.date(2026, 11, 2)  # a Monday
UTC = datetime.timezone.utc


def at(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=UTC)


class ProcessingSlotTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Online Stylist", online_bookable=True
        )
        self.client = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Example"
        )
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        RosterPattern.objects.create(
            staff_member=self.staff, weekday=0,
            start_time=datetime.time(9, 0), end_time=datetime.time(17, 0),
        )
        self.colour = Service.objects.create(
            category=category, name="Colour", service_minutes=0,
            apply_minutes=30, processing_minutes=60, finishing_minutes=30,
        )
        # Candidate: total 60 — apply 15, process 30, finish 15.
        self.gloss = Service.objects.create(
            category=category, name="Gloss", service_minutes=0,
            apply_minutes=15, processing_minutes=30, finishing_minutes=15,
        )
        Appointment.objects.create(
            client=self.client, staff_member=self.staff, service=self.colour,
            start=at(MONDAY, 10), end=at(MONDAY, 12),
        )

    def test_start_inside_process_window_is_offered(self):
        starts = available_slots(self.staff, MONDAY, self.gloss)
        self.assertIn(at(MONDAY, 10, 30), starts)

    def test_start_whose_finish_hits_blocking_finish_is_not_offered(self):
        starts = available_slots(self.staff, MONDAY, self.gloss)
        self.assertNotIn(at(MONDAY, 10, 45), starts)

    def test_start_whose_apply_hits_blocking_apply_is_not_offered(self):
        starts = available_slots(self.staff, MONDAY, self.gloss)
        self.assertNotIn(at(MONDAY, 10, 15), starts)
        self.assertNotIn(at(MONDAY, 10), starts)

    def test_zero_processing_service_behaves_as_before(self):
        haircut = Service.objects.create(
            category=self.colour.category, name="Haircut", service_minutes=45,
        )
        Appointment.objects.create(
            client=self.client, staff_member=self.staff, service=haircut,
            start=at(MONDAY, 14), end=at(MONDAY, 14, 45),
        )
        starts = available_slots(self.staff, MONDAY, haircut)
        self.assertIn(at(MONDAY, 13, 15), starts)   # ends exactly at 14:00
        self.assertNotIn(at(MONDAY, 13, 30), starts)
        self.assertNotIn(at(MONDAY, 14), starts)
        self.assertIn(at(MONDAY, 14, 45), starts)
