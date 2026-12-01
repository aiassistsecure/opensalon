import datetime

from django.test import TestCase

from bookings.models import Appointment, TurnEntry
from bookings.turns import (
    call_next,
    convert_to_appointment,
    next_up,
    taken_map,
    turns_taken_today,
    waiting_queue,
)
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory
from team.models import RosterPattern, StaffMember

UTC = datetime.timezone.utc
TODAY = datetime.date.today()
YESTERDAY = TODAY - datetime.timedelta(days=1)


class TurnEntryTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        self.staff2 = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist Two")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=cat, name="Haircut", service_minutes=45)

    def _entry(self, guest_name="Walk-in Guest", **kw):
        kw.setdefault("salon", self.salon)
        return TurnEntry.objects.create(guest_name=guest_name, **kw)

    def _age(self, entry, days):
        """Move an entry's arrival back ``days`` days."""
        when = datetime.datetime.combine(
            TODAY - datetime.timedelta(days=days),
            datetime.time(9, 0), tzinfo=UTC)
        TurnEntry.objects.filter(pk=entry.pk).update(created_at=when)
        entry.refresh_from_db()

    def test_creation_defaults(self):
        e = self._entry()
        self.assertEqual(e.status, TurnEntry.Status.WAITING)
        self.assertEqual(e.source, TurnEntry.Source.DESK)
        self.assertEqual(e.phone, "")
        self.assertIsNone(e.service)
        self.assertIsNone(e.requested_staff)
        self.assertIsNone(e.assigned_staff)
        self.assertIsNone(e.called_at)
        self.assertIsNone(e.seated_at)
        self.assertIsNotNone(e.created_at)
        self.assertIsNotNone(e.updated_at)

    def test_creation_with_all_fields(self):
        now = datetime.datetime.now(tz=UTC)
        e = self._entry(
            "Named Guest", phone="555-0100", service=self.service,
            requested_staff=self.staff, assigned_staff=self.staff2,
            status=TurnEntry.Status.IN_SERVICE,
            source=TurnEntry.Source.QR, called_at=now, seated_at=now)
        self.assertEqual(e.service, self.service)
        self.assertEqual(e.requested_staff, self.staff)
        self.assertEqual(e.assigned_staff, self.staff2)
        self.assertEqual(e.status, "in_service")
        self.assertEqual(e.source, "qr")

    def test_waiting_queue_arrival_order_waiting_only(self):
        first = self._entry("First")
        second = self._entry("Second")
        third = self._entry("Third")
        self._entry("Called", status=TurnEntry.Status.CALLED)
        self._entry("Gone", status=TurnEntry.Status.LEFT)
        other = Salon.objects.create(name="Other", timezone="UTC")
        self._entry("Elsewhere", salon=other)
        rows = list(waiting_queue(self.salon))
        self.assertEqual([e.pk for e in rows],
                         [first.pk, second.pk, third.pk])
        self.assertEqual(list(waiting_queue(None)), [])

    def test_turns_taken_today_counts_in_service_and_done(self):
        self._entry("A", assigned_staff=self.staff,
                    status=TurnEntry.Status.IN_SERVICE)
        self._entry("B", assigned_staff=self.staff,
                    status=TurnEntry.Status.DONE)
        self._entry("C", assigned_staff=self.staff,
                    status=TurnEntry.Status.WAITING)
        self._entry("D", assigned_staff=self.staff,
                    status=TurnEntry.Status.CALLED)
        self._entry("E", assigned_staff=self.staff,
                    status=TurnEntry.Status.LEFT)
        self.assertEqual(turns_taken_today(self.salon, self.staff, TODAY), 2)

    def test_turns_taken_today_only_that_member_and_day(self):
        self._entry("Mine", assigned_staff=self.staff,
                    status=TurnEntry.Status.DONE)
        self._entry("Theirs", assigned_staff=self.staff2,
                    status=TurnEntry.Status.DONE)
        self._entry("Unassigned", status=TurnEntry.Status.DONE)
        old = self._entry("Yesterday", assigned_staff=self.staff,
                          status=TurnEntry.Status.DONE)
        self._age(old, 1)
        other = Salon.objects.create(name="Other", timezone="UTC")
        self._entry("Elsewhere", salon=other, assigned_staff=self.staff,
                    status=TurnEntry.Status.DONE)
        self.assertEqual(turns_taken_today(self.salon, self.staff, TODAY), 1)
        self.assertEqual(turns_taken_today(self.salon, self.staff2, TODAY), 1)
        self.assertEqual(
            turns_taken_today(self.salon, self.staff, YESTERDAY), 1)
        self.assertEqual(turns_taken_today(None, self.staff, TODAY), 0)
        self.assertEqual(turns_taken_today(self.salon, None, TODAY), 0)

    def test_taken_map_matches_the_per_member_reads(self):
        self._entry("A", assigned_staff=self.staff,
                    status=TurnEntry.Status.IN_SERVICE)
        done = self._entry("B", assigned_staff=self.staff,
                           status=TurnEntry.Status.DONE)
        self._entry("C", assigned_staff=self.staff2,
                    status=TurnEntry.Status.DONE)
        self._entry("Unassigned", status=TurnEntry.Status.DONE)
        self._entry("Waiting", assigned_staff=self.staff,
                    status=TurnEntry.Status.WAITING)
        old = self._entry("Yesterday", assigned_staff=self.staff,
                          status=TurnEntry.Status.DONE)
        self._age(old, 1)
        taken = taken_map(self.salon, TODAY)
        self.assertEqual(
            taken[self.staff.pk][0],
            turns_taken_today(self.salon, self.staff, TODAY))
        self.assertEqual(taken[self.staff.pk], (2, done.created_at))
        self.assertEqual(taken[self.staff2.pk][0], 1)
        self.assertNotIn(None, taken)
        self.assertEqual(taken_map(None, TODAY), {})


class TurnRotationTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(
            name="Example Salon", timezone="UTC", turn_rotation_enabled=True)
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        self.staff2 = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist Two")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=cat, name="Haircut", service_minutes=45)
        for member in (self.staff, self.staff2):
            RosterPattern.objects.create(
                staff_member=member, weekday=TODAY.weekday(),
                start_time=datetime.time(9, 0), end_time=datetime.time(17, 0))

    def _entry(self, guest_name="Walk-in Guest", **kw):
        kw.setdefault("salon", self.salon)
        return TurnEntry.objects.create(guest_name=guest_name, **kw)

    def test_next_up_picks_a_working_member(self):
        self.assertIn(next_up(self.salon, TODAY), (self.staff, self.staff2))

    def test_next_up_skips_member_not_working_that_day(self):
        RosterPattern.objects.filter(staff_member=self.staff2).delete()
        self.assertEqual(next_up(self.salon, TODAY), self.staff)

    def test_rotation_alternates_on_turns_taken(self):
        first = next_up(self.salon, TODAY)
        other = self.staff2 if first == self.staff else self.staff
        self._entry("Served", assigned_staff=first,
                    status=TurnEntry.Status.DONE)
        self.assertEqual(next_up(self.salon, TODAY), other)

    def test_capability_filter_excludes_member_without_the_service(self):
        from team.models import StaffService
        StaffService.objects.create(
            staff_member=self.staff2, service=self.service, enabled=True)
        self.assertEqual(
            next_up(self.salon, TODAY, service=self.service), self.staff2)

    def test_call_next_assigns_rotation_for_unlocked_entry(self):
        self._entry("Served", assigned_staff=self.staff,
                    status=TurnEntry.Status.DONE)
        entry = self._entry("Waiting")
        called = call_next(self.salon, TODAY)
        self.assertEqual(called.pk, entry.pk)
        self.assertEqual(called.assigned_staff, self.staff2)
        self.assertEqual(called.status, TurnEntry.Status.CALLED)
        self.assertIsNotNone(called.called_at)

    def test_call_next_locked_request_wins_over_rotation(self):
        # The guest asked for Stylist One: even though the rotation
        # would pick Stylist Two (One already took a turn), the
        # entry is locked to the requested stylist.
        self._entry("Served", assigned_staff=self.staff,
                    status=TurnEntry.Status.DONE)
        entry = self._entry("Waiting", requested_staff=self.staff)
        called = call_next(self.salon, TODAY)
        self.assertEqual(called.pk, entry.pk)
        self.assertEqual(called.assigned_staff, self.staff)
        self.assertEqual(called.status, TurnEntry.Status.CALLED)
        self.assertIsNotNone(called.called_at)

    def test_call_next_locked_ineligible_calls_around(self):
        # Head of queue is locked to Stylist Two, who is not
        # working today: the call goes around them to the next
        # unlocked entry, and the locked entry stays waiting.
        RosterPattern.objects.filter(staff_member=self.staff2).delete()
        locked = self._entry("Locked", requested_staff=self.staff2)
        nxt = self._entry("Next")
        called = call_next(self.salon, TODAY)
        self.assertEqual(called.pk, nxt.pk)
        self.assertEqual(called.assigned_staff, self.staff)
        locked.refresh_from_db()
        self.assertEqual(locked.status, TurnEntry.Status.WAITING)
        self.assertIsNone(locked.assigned_staff)

    def test_call_next_locked_only_queue_ineligible_returns_none(self):
        RosterPattern.objects.filter(staff_member=self.staff2).delete()
        locked = self._entry("Locked", requested_staff=self.staff2)
        self.assertIsNone(call_next(self.salon, TODAY))
        locked.refresh_from_db()
        self.assertEqual(locked.status, TurnEntry.Status.WAITING)

    def test_call_next_empty_queue_and_nobody_working(self):
        self.assertIsNone(call_next(self.salon, TODAY))
        self._entry("Waiting")
        RosterPattern.objects.all().delete()
        self.assertIsNone(call_next(self.salon, TODAY))


class TurnRotationOffTests(TestCase):
    """Rotation defaults OFF: call_next is a no-op and the desk
    works the queue by hand."""

    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        RosterPattern.objects.create(
            staff_member=self.staff, weekday=TODAY.weekday(),
            start_time=datetime.time(9, 0), end_time=datetime.time(17, 0))

    def test_rotation_defaults_off_on_the_salon(self):
        self.assertFalse(self.salon.turn_rotation_enabled)

    def test_call_next_off_returns_none_and_touches_nothing(self):
        entry = TurnEntry.objects.create(
            salon=self.salon, guest_name="Waiting",
            requested_staff=self.staff)
        self.assertIsNone(call_next(self.salon, TODAY))
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.WAITING)
        self.assertIsNone(entry.assigned_staff)
        self.assertIsNone(entry.called_at)


class TurnConversionTests(TestCase):
    """FT-5: one tap converts a turn into a day-book appointment."""

    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        self.staff2 = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist Two")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=cat, name="Haircut", service_minutes=45)
        self.now = datetime.datetime(2026, 11, 30, 10, 30, tzinfo=UTC)

    def _entry(self, guest_name="Walk-in Guest", **kw):
        kw.setdefault("salon", self.salon)
        kw.setdefault("service", self.service)
        return TurnEntry.objects.create(guest_name=guest_name, **kw)

    def test_conversion_creates_the_appointment(self):
        entry = self._entry("Guest One", assigned_staff=self.staff)
        appt = convert_to_appointment(entry, now=self.now)
        self.assertEqual(appt.staff_member, self.staff)
        self.assertEqual(appt.service, self.service)
        self.assertEqual(appt.service_name, "Haircut")
        self.assertEqual(appt.start, self.now)
        self.assertEqual(appt.end, self.now + datetime.timedelta(minutes=45))
        self.assertEqual(appt.status, Appointment.Status.BOOKED)
        self.assertEqual(appt.origin, Appointment.Origin.WALK_IN)
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.IN_SERVICE)
        self.assertEqual(entry.appointment, appt)
        self.assertEqual(entry.seated_at, self.now)

    def test_conversion_uses_requested_staff_and_credits_them(self):
        entry = self._entry("Guest Two", requested_staff=self.staff2)
        # Turn credit belongs to the arrival date, including in this historical fixture.
        TurnEntry.objects.filter(pk=entry.pk).update(created_at=self.now)
        appt = convert_to_appointment(entry, now=self.now)
        self.assertEqual(appt.staff_member, self.staff2)
        entry.refresh_from_db()
        self.assertEqual(entry.assigned_staff, self.staff2)
        self.assertEqual(
            turns_taken_today(self.salon, self.staff2, self.now.date()), 1)

    def test_conversion_from_called(self):
        entry = self._entry(
            "Guest Three", assigned_staff=self.staff,
            status=TurnEntry.Status.CALLED, called_at=self.now)
        appt = convert_to_appointment(entry, now=self.now)
        self.assertEqual(appt.staff_member, self.staff)
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.IN_SERVICE)

    def test_conversion_links_existing_client_by_phone(self):
        client = Client.objects.create(
            salon=self.salon, first_name="Known", last_name="Guest",
            phone="555-0100")
        entry = self._entry(
            "Known Guest", phone="555-0100", assigned_staff=self.staff)
        appt = convert_to_appointment(entry, now=self.now)
        self.assertEqual(appt.client, client)
        self.assertEqual(Client.objects.filter(salon=self.salon).count(), 1)

    def test_conversion_creates_client_from_guest_name(self):
        entry = self._entry(
            "Mary Jane Watson", phone="555-0199", assigned_staff=self.staff)
        appt = convert_to_appointment(entry, now=self.now)
        self.assertEqual(appt.client.first_name, "Mary")
        self.assertEqual(appt.client.last_name, "Jane Watson")
        self.assertEqual(appt.client.phone, "555-0199")
        self.assertEqual(appt.client.salon, self.salon)

    def test_no_service_raises_and_writes_nothing(self):
        entry = self._entry("Guest", service=None, assigned_staff=self.staff)
        with self.assertRaises(ValueError):
            convert_to_appointment(entry, now=self.now)
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.WAITING)
        self.assertIsNone(entry.appointment)
        self.assertEqual(Appointment.objects.count(), 0)

    def test_no_stylist_raises_and_writes_nothing(self):
        entry = self._entry("Guest")
        with self.assertRaises(ValueError):
            convert_to_appointment(entry, now=self.now)
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.WAITING)
        self.assertEqual(Appointment.objects.count(), 0)
        self.assertEqual(Client.objects.count(), 0)

    def test_cannot_convert_twice(self):
        entry = self._entry("Guest", assigned_staff=self.staff)
        convert_to_appointment(entry, now=self.now)
        with self.assertRaises(ValueError):
            convert_to_appointment(entry, now=self.now)
        self.assertEqual(Appointment.objects.count(), 1)

    def test_finished_entry_cannot_convert(self):
        entry = self._entry(
            "Guest", assigned_staff=self.staff,
            status=TurnEntry.Status.DONE)
        with self.assertRaises(ValueError):
            convert_to_appointment(entry, now=self.now)
        self.assertEqual(Appointment.objects.count(), 0)
