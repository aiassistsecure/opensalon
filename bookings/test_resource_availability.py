"""RES-2: availability honours resource constraints, both doors.

A required resource (RES-1) is salon-wide: an appointment with
another stylist consuming the last unit blocks a candidate slot
at the desk door (``bookings.availability``) and at the online
door (``onlinebooking``), which shares the same logic. Resources
are held for an appointment's full span, so PT-2's stylist
processing window does not free the chair — but a candidate that
needs no resource keeps the PT-2 behaviour unchanged.
"""
import datetime

from django.test import TestCase

from bookings.availability import available_slots
from bookings.models import Appointment
from clients.models import Client
from onlinebooking.services import bookable_slots
from onlinebooking.slots import available_slots as online_start_times
from saloncore.models import (
    Resource, Salon, Service, ServiceCategory, ServiceResourceRequirement,
)
from team.models import RosterPattern, StaffMember

MONDAY = datetime.date(2026, 11, 2)  # a Monday
UTC = datetime.timezone.utc


def at(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=UTC)


class ResourceAvailabilityTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.category = ServiceCategory.objects.create(
            salon=self.salon, name="Hair")
        self.client = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Example")
        self.staff = []
        for name in ("Stylist One", "Stylist Two", "Stylist Three"):
            member = StaffMember.objects.create(
                salon=self.salon, display_name=name)
            RosterPattern.objects.create(
                staff_member=member, weekday=0,
                start_time=datetime.time(9, 0),
                end_time=datetime.time(17, 0))
            self.staff.append(member)
        self.chair = Resource.objects.create(
            salon=self.salon, name="Chair 1", kind="chair", capacity=1)
        self.room = Resource.objects.create(
            salon=self.salon, name="Room A", kind="room", capacity=2)
        self.colour = Service.objects.create(
            category=self.category, name="Colour", service_minutes=60)
        self.cut = Service.objects.create(
            category=self.category, name="Cut", service_minutes=60)
        self.plain = Service.objects.create(
            category=self.category, name="Consult", service_minutes=60)
        for svc in (self.colour, self.cut):
            ServiceResourceRequirement.objects.create(
                service=svc, resource=self.chair, quantity=1)
        # Another stylist occupies the only chair 10:00-11:00.
        Appointment.objects.create(
            client=self.client, staff_member=self.staff[1],
            service=self.colour, start=at(MONDAY, 10), end=at(MONDAY, 11))

    def _offered(self, result, member, service, start):
        total = datetime.timedelta(minutes=service.total_minutes)
        entry = next(r for r in result if r.staff_member == member)
        return any(
            i.start <= start and start + total <= i.end
            for i in entry.intervals)

    def _desk(self, service, start, member=None):
        return self._offered(
            available_slots(self.salon, MONDAY, service=service),
            member or self.staff[0], service, start)

    def test_resource_conflict_blocks_desk_slot(self):
        self.assertFalse(self._desk(self.cut, at(MONDAY, 10)))
        self.assertFalse(self._desk(self.cut, at(MONDAY, 10, 30)))

    def test_extra_service_holds_resource_only_during_its_line(self):
        visit = Appointment.objects.get(staff_member=self.staff[1])
        visit.service = self.plain
        visit.end = at(MONDAY, 12)
        visit.additional_services = [{
            "service_id": self.colour.pk, "service_name": self.colour.name,
            "minutes": 60, "phases": [0, 60, 0, 0],
        }]
        visit.save()
        self.assertTrue(self._desk(self.cut, at(MONDAY, 10)))
        self.assertFalse(self._desk(self.cut, at(MONDAY, 11)))
        self.assertTrue(self._desk(self.cut, at(MONDAY, 12)))

    def test_resource_free_times_still_offered(self):
        self.assertTrue(self._desk(self.cut, at(MONDAY, 9)))
        self.assertTrue(self._desk(self.cut, at(MONDAY, 11)))

    def test_non_required_resource_does_not_block(self):
        self.assertTrue(self._desk(self.plain, at(MONDAY, 10)))

    def test_resource_conflict_blocks_online_door(self):
        result = bookable_slots(self.salon, self.cut, MONDAY)
        self.assertFalse(self._offered(
            result, self.staff[0], self.cut, at(MONDAY, 10)))
        self.assertTrue(self._offered(
            result, self.staff[0], self.cut, at(MONDAY, 11)))
        starts = online_start_times(self.staff[0], MONDAY, self.cut)
        self.assertNotIn(at(MONDAY, 10), starts)
        self.assertIn(at(MONDAY, 11), starts)

    def test_cancelled_appointment_frees_resource(self):
        appt = Appointment.objects.get(staff_member=self.staff[1])
        appt.status = Appointment.Status.CANCELLED
        appt.save()
        self.assertTrue(self._desk(self.cut, at(MONDAY, 10)))

    def test_capacity_two_allows_one_overlap_but_not_two(self):
        spa = Service.objects.create(
            category=self.category, name="Spa", service_minutes=60)
        ServiceResourceRequirement.objects.create(
            service=spa, resource=self.room, quantity=1)
        Appointment.objects.create(
            client=self.client, staff_member=self.staff[1],
            service=spa, start=at(MONDAY, 13), end=at(MONDAY, 14))
        self.assertTrue(self._desk(spa, at(MONDAY, 13)))
        Appointment.objects.create(
            client=self.client, staff_member=self.staff[2],
            service=spa, start=at(MONDAY, 13), end=at(MONDAY, 14))
        self.assertFalse(self._desk(spa, at(MONDAY, 13)))

    def test_quantity_two_blocked_by_single_unit_in_use(self):
        duo = Service.objects.create(
            category=self.category, name="Duo Room", service_minutes=60)
        ServiceResourceRequirement.objects.create(
            service=duo, resource=self.room, quantity=2)
        spa = Service.objects.create(
            category=self.category, name="Spa Q", service_minutes=60)
        ServiceResourceRequirement.objects.create(
            service=spa, resource=self.room, quantity=1)
        Appointment.objects.create(
            client=self.client, staff_member=self.staff[1],
            service=spa, start=at(MONDAY, 15), end=at(MONDAY, 16))
        self.assertFalse(self._desk(duo, at(MONDAY, 15)))
        self.assertTrue(self._desk(duo, at(MONDAY, 16)))

    def test_processing_window_does_not_free_the_resource(self):
        # PT-2: the stylist is free during processing, the chair
        # is not. Existing phased colour 10:00-12:00 with the
        # same stylist: gloss needing the chair is blocked at
        # 10:30; gloss needing nothing is still offered (PT-2).
        phased = Service.objects.create(
            category=self.category, name="Phased Colour",
            service_minutes=0, apply_minutes=30,
            processing_minutes=60, finishing_minutes=30)
        ServiceResourceRequirement.objects.create(
            service=phased, resource=self.chair, quantity=1)
        gloss_chair = Service.objects.create(
            category=self.category, name="Gloss Chair",
            service_minutes=0, apply_minutes=15,
            processing_minutes=30, finishing_minutes=15)
        ServiceResourceRequirement.objects.create(
            service=gloss_chair, resource=self.chair, quantity=1)
        gloss_plain = Service.objects.create(
            category=self.category, name="Gloss Plain",
            service_minutes=0, apply_minutes=15,
            processing_minutes=30, finishing_minutes=15)
        Appointment.objects.create(
            client=self.client, staff_member=self.staff[0],
            service=phased, start=at(MONDAY, 10), end=at(MONDAY, 12))
        self.assertFalse(self._desk(gloss_chair, at(MONDAY, 10, 30)))
        self.assertTrue(self._desk(gloss_plain, at(MONDAY, 10, 30)))
