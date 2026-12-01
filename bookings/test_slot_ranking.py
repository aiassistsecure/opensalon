import datetime

from django.test import TestCase

from bookings.models import Appointment
from bookings.slot_ranking import desk_slot_starts, rank_slot_starts
from clients.models import Client
from onlinebooking.slots import available_slots as online_slots
from saloncore.models import Salon, Service, ServiceCategory
from team.models import RosterPattern, StaffMember

MON = datetime.date(2026, 11, 2)  # Monday
UTC = datetime.timezone.utc


def at(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=UTC)


class SlotRankingTests(TestCase):
    """Day shape (roster 09:00-17:00, 60-minute service):
    appointments 09-10, 11-13, 14:45-17 leave gaps 10-11 (exact
    60) and 13-14:45 (105). Candidates at 15-minute steps:
    10:00 exact; 13:00 clean (0/45); 13:45 clean (45/0);
    13:15 fragmenting (15/30); 13:30 fragmenting (30/15).
    """

    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist", online_bookable=True)
        self.client = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Example")
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=category, name="Haircut", service_minutes=60)
        RosterPattern.objects.create(
            staff_member=self.staff, weekday=0,
            start_time=datetime.time(9, 0), end_time=datetime.time(17, 0))
        for start, end in [(at(MON, 9), at(MON, 10)), (at(MON, 11), at(MON, 13)),
                           (at(MON, 14, 45), at(MON, 17))]:
            Appointment.objects.create(
                client=self.client, staff_member=self.staff,
                service=self.service, start=start, end=end)
        self.expected = [at(MON, 10), at(MON, 13), at(MON, 13, 45),
                         at(MON, 13, 15), at(MON, 13, 30)]

    def test_ranking_prefers_exact_then_clean_then_fragmenting(self):
        shuffled = [at(MON, 13, 30), at(MON, 13, 45), at(MON, 10),
                    at(MON, 13, 15), at(MON, 13)]
        self.assertEqual(
            rank_slot_starts(self.staff, MON, 60, shuffled), self.expected)

    def test_equal_scores_keep_start_time_order(self):
        # 13:00 and 13:45 are both clean with 45 total remainder;
        # reversed input must still come out in start order.
        pair = [at(MON, 13, 45), at(MON, 13)]
        self.assertEqual(rank_slot_starts(self.staff, MON, 60, pair), pair[::-1])

    def test_both_doors_return_the_same_order(self):
        self.assertEqual(online_slots(self.staff, MON, 60), self.expected)
        self.assertEqual(desk_slot_starts(self.staff, MON, 60), self.expected)
        self.assertEqual(online_slots(self.staff, MON, 60),
                         desk_slot_starts(self.staff, MON, 60))

    def test_slot_in_no_gap_ranks_last(self):
        outside = at(MON, 8)  # before the rostered window / any gap
        ranked = rank_slot_starts(self.staff, MON, 60, [outside, at(MON, 10)])
        self.assertEqual(ranked, [at(MON, 10), outside])
