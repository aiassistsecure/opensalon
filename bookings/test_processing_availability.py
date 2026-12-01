"""PT-2: availability honours processing windows (bookings door).

An existing appointment blocks only its non-process segments;
a candidate booking fits when its own blocking segments avoid
every other appointment's blocking segments. Process-vs-anything
overlap is fine; blocking-vs-blocking is not.
"""
import datetime
from decimal import Decimal

from django.test import TestCase

from bookings.availability import available_slots
from bookings.models import Appointment
from clients.models import Client
from saloncore.models import (
    Salon, Service, ServiceCategory, ServicePrice, StaffLevel,
)
from team.models import RosterPattern, StaffMember

MONDAY = datetime.date(2026, 11, 2)  # a Monday
UTC = datetime.timezone.utc


def at(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=UTC)


class ProcessingAvailabilityTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One"
        )
        self.client = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Example"
        )
        self.category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        RosterPattern.objects.create(
            staff_member=self.staff, weekday=0,
            start_time=datetime.time(9, 0), end_time=datetime.time(17, 0),
        )
        # Existing booking 10:00-12:00: apply 10:00-10:30 blocks,
        # process 10:30-11:30 does NOT block, finish 11:30-12:00 blocks.
        self.colour = Service.objects.create(
            category=self.category, name="Colour", service_minutes=0,
            apply_minutes=30, processing_minutes=60, finishing_minutes=30,
        )
        # Candidate: total 60 — apply 15, process 30, finish 15.
        self.gloss = Service.objects.create(
            category=self.category, name="Gloss", service_minutes=0,
            apply_minutes=15, processing_minutes=30, finishing_minutes=15,
        )
        Appointment.objects.create(
            client=self.client, staff_member=self.staff, service=self.colour,
            start=at(MONDAY, 10), end=at(MONDAY, 12),
        )

    def _intervals(self, result):
        entry = next(r for r in result if r.staff_member == self.staff)
        return [(i.start, i.end) for i in entry.intervals]

    def _offered(self, service, start):
        total = datetime.timedelta(minutes=service.total_minutes)
        return any(
            iv_start <= start and start + total <= iv_end
            for iv_start, iv_end in self._intervals(
                available_slots(self.salon, MONDAY, service=service)
            )
        )

    def test_process_window_is_free_without_a_candidate(self):
        self.assertEqual(
            self._intervals(available_slots(self.salon, MONDAY)),
            [(at(MONDAY, 9), at(MONDAY, 10)),
             (at(MONDAY, 10, 30), at(MONDAY, 11, 30)),
             (at(MONDAY, 12), at(MONDAY, 17))],
        )

    def test_extra_processing_window_and_resized_finish(self):
        visit = Appointment.objects.get(client=self.client)
        visit.additional_services = [{
            "service_id": self.gloss.pk, "service_name": self.gloss.name,
            "minutes": 60, "phases": [15, 0, 30, 15],
        }]
        visit.end = at(MONDAY, 13, 15)
        visit.save()
        intervals = self._intervals(available_slots(self.salon, MONDAY))
        self.assertIn((at(MONDAY, 12, 15), at(MONDAY, 12, 45)), intervals)
        self.assertIn((at(MONDAY, 13, 15), at(MONDAY, 17)), intervals)
        self.assertNotIn((at(MONDAY, 13), at(MONDAY, 17)), intervals)

    def test_overlap_inside_process_is_accepted(self):
        # 10:30 start: apply 10:30-10:45 and finish 11:15-11:30
        # both land inside the colour's process window.
        self.assertTrue(self._offered(self.gloss, at(MONDAY, 10, 30)))

    def test_overlap_into_finish_is_rejected(self):
        # 10:45 start: finish 11:30-11:45 collides with the
        # colour's blocking finish segment 11:30-12:00.
        self.assertFalse(self._offered(self.gloss, at(MONDAY, 10, 45)))

    def test_overlap_into_apply_is_rejected(self):
        # 10:15 start: apply 10:15-10:30 collides with the
        # colour's blocking apply segment 10:00-10:30.
        self.assertFalse(self._offered(self.gloss, at(MONDAY, 10, 15)))

    def test_candidate_process_may_overlap_existing_blocking(self):
        # Long candidate at 9:30: its process segment (10:00-11:00)
        # overlaps the colour's apply blocking — allowed; its own
        # blocking runs (9:30-10:00, finish 11:00-11:30 inside the
        # colour's process window) collide with nothing blocking.
        long_colour = Service.objects.create(
            category=self.category, name="Long Colour", service_minutes=0,
            apply_minutes=30, processing_minutes=60, finishing_minutes=30,
        )
        self.assertTrue(self._offered(long_colour, at(MONDAY, 9, 30)))

    def test_zero_processing_blocks_full_span_as_before(self):
        haircut = Service.objects.create(
            category=self.category, name="Haircut", service_minutes=45,
        )
        Appointment.objects.create(
            client=self.client, staff_member=self.staff, service=haircut,
            start=at(MONDAY, 14), end=at(MONDAY, 14, 45),
        )
        intervals = self._intervals(
            available_slots(self.salon, MONDAY, service=haircut)
        )
        self.assertIn((at(MONDAY, 12), at(MONDAY, 14)), intervals)
        self.assertIn((at(MONDAY, 14, 45), at(MONDAY, 17)), intervals)
        self.assertFalse(self._offered(haircut, at(MONDAY, 14, 15)))

    def test_per_level_override_can_remove_the_process_window(self):
        # The stylist's level overrides processing to 0, so the
        # existing colour appointment blocks its full span and
        # the 10:30 gloss placement disappears.
        level = StaffLevel.objects.create(salon=self.salon, name="Senior")
        self.staff.staff_level = level
        self.staff.save()
        ServicePrice.objects.create(
            service=self.colour, staff_level=level,
            amount=Decimal("80.00"), processing_minutes=0,
        )
        self.assertEqual(
            self._intervals(available_slots(self.salon, MONDAY)),
            [(at(MONDAY, 9), at(MONDAY, 10)), (at(MONDAY, 12), at(MONDAY, 17))],
        )
        self.assertFalse(self._offered(self.gloss, at(MONDAY, 10, 30)))
