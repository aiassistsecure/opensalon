import datetime
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from bookings.gaps import detect_gaps, find_gaps, gaps_for_days
from bookings.models import Appointment, Break
from clients.models import Client
from saloncore.models import (
    Salon, Service, ServiceCategory, ServicePrice, StaffLevel,
)
from team.models import RosterPattern, StaffMember

MON = datetime.date(2026, 11, 2)  # Monday
UTC = datetime.timezone.utc


def at(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=UTC)


class FindGapsTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.level = StaffLevel.objects.create(salon=self.salon, name="Level 1")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One", staff_level=self.level)
        self.client = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Example")
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=category, name="Haircut", service_minutes=60)

    def _appt(self, start, end, **kw):
        return Appointment.objects.create(
            client=self.client, staff_member=self.staff,
            service=self.service, start=start, end=end, **kw)

    def _pattern(self, start=(9, 0), end=(17, 0)):
        return RosterPattern.objects.create(
            staff_member=self.staff, weekday=0,
            start_time=datetime.time(*start), end_time=datetime.time(*end))

    def test_query_count_is_independent_of_rostered_staff(self):
        self._pattern()
        days = [MON, MON + datetime.timedelta(days=1)]
        with CaptureQueriesContext(connection) as baseline:
            gaps_for_days(self.salon, [self.staff], days)
        members = [self.staff]
        for i in range(5):
            member = StaffMember.objects.create(salon=self.salon, display_name=f"Stylist {i}")
            RosterPattern.objects.create(staff_member=member, weekday=0,
                                        start_time=datetime.time(9), end_time=datetime.time(17))
            members.append(member)
        with self.assertNumQueries(len(baseline)):
            result = gaps_for_days(self.salon, members, days)
        self.assertEqual(len(result), 6)

    def test_service_projection_before_processing_time_migration(self):
        for stored, expected in ((None, 0), (15, 15)):
            service = Service.from_db("default", ["id", "apply_minutes"], [1, stored])
            self.assertEqual(service.apply_minutes, expected)
        partial = Service.from_db("default", ["id"], [1])
        self.assertIn("apply_minutes", partial.get_deferred_fields())

    def test_empty_day_is_one_full_window_gap(self):
        self._pattern()
        (gap,) = find_gaps(self.staff, MON)
        self.assertEqual((gap.start, gap.end), (at(MON, 9), at(MON, 17)))
        self.assertEqual(gap.duration_minutes, 480)
        self.assertEqual(gap.staff_member_id, self.staff.pk)

    def test_fully_booked_day_has_no_gaps(self):
        self._pattern()
        self._appt(at(MON, 9), at(MON, 13))
        self._appt(at(MON, 13), at(MON, 17))
        self.assertEqual(find_gaps(self.staff, MON), [])

    def test_gap_below_threshold_is_excluded(self):
        self._pattern()
        self._appt(at(MON, 9), at(MON, 12))
        self._appt(at(MON, 12, 15), at(MON, 17))  # 15-minute hole
        self.assertEqual(find_gaps(self.staff, MON), [])
        (gap,) = find_gaps(self.staff, MON, threshold_minutes=15)
        self.assertEqual(gap.duration_minutes, 15)

    def test_multiple_gaps_are_ordered(self):
        self._pattern()
        self._appt(at(MON, 10), at(MON, 11))
        self._appt(at(MON, 13), at(MON, 14))
        gaps = find_gaps(self.staff, MON)
        self.assertEqual(
            [(g.start, g.end) for g in gaps],
            [(at(MON, 9), at(MON, 10)), (at(MON, 11), at(MON, 13)),
             (at(MON, 14), at(MON, 17))],
        )
        self.assertEqual([g.duration_minutes for g in gaps], [60, 120, 180])

    def test_day_boundaries_clip_spilling_appointments(self):
        self._pattern()
        self._appt(at(MON, 6), at(MON, 10))   # starts before the window
        self._appt(at(MON, 16), at(MON, 20))  # ends after the window
        (gap,) = find_gaps(self.staff, MON)
        self.assertEqual((gap.start, gap.end), (at(MON, 10), at(MON, 16)))

    def test_cancelled_and_no_show_do_not_block(self):
        self._pattern()
        self._appt(at(MON, 9), at(MON, 12), status=Appointment.Status.CANCELLED)
        self._appt(at(MON, 12), at(MON, 17), status=Appointment.Status.NO_SHOW)
        (gap,) = find_gaps(self.staff, MON)
        self.assertEqual(gap.duration_minutes, 480)

    def test_break_blocks_its_span(self):
        self._pattern()
        Break.objects.create(
            staff_member=self.staff, start=at(MON, 12), end=at(MON, 13))
        gaps = find_gaps(self.staff, MON)
        self.assertEqual([g.duration_minutes for g in gaps], [180, 240])

    def test_unrostered_day_has_no_gaps(self):
        self._appt(at(MON, 9), at(MON, 10))
        self.assertEqual(find_gaps(self.staff, MON), [])
        self.assertEqual(find_gaps(None, MON), [])

    def test_value_estimate_uses_the_days_own_rate(self):
        self._pattern()
        ServicePrice.objects.create(
            service=self.service, staff_level=self.level,
            amount=Decimal("60.00"))
        self._appt(at(MON, 9), at(MON, 10))  # 60 min at $60 -> $1/min
        (gap,) = find_gaps(self.staff, MON)
        self.assertEqual(gap.duration_minutes, 420)
        self.assertEqual(gap.estimated_value, Decimal("420.00"))

    def test_value_estimate_prefers_price_override(self):
        self._pattern()
        self._appt(at(MON, 9), at(MON, 11),
                   price_override=Decimal("90.00"))  # $0.75/min
        (gap,) = find_gaps(self.staff, MON)
        self.assertEqual(gap.estimated_value, Decimal("270.00"))

    def test_value_estimate_falls_back_to_price_book_average(self):
        self._pattern()
        ServicePrice.objects.create(
            service=self.service, staff_level=self.level,
            amount=Decimal("120.00"))  # 60-min service -> $2/min
        (gap,) = find_gaps(self.staff, MON)  # empty day, no appointments
        self.assertEqual(gap.estimated_value, Decimal("960.00"))

    def test_value_estimate_is_none_without_any_price_source(self):
        self._pattern()
        (gap,) = find_gaps(self.staff, MON)
        self.assertIsNone(gap.estimated_value)

    def test_detect_gaps_alias_and_as_dict(self):
        self._pattern()
        (gap,) = detect_gaps(self.staff, MON)
        data = gap.as_dict()
        self.assertEqual(data["duration_minutes"], 480)
        self.assertEqual(data["staff_member_id"], self.staff.pk)
        self.assertEqual(data["start"], at(MON, 9).isoformat())
