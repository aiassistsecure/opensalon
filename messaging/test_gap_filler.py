import datetime

from django.test import TestCase

from bookings.gaps import find_gaps
from bookings.models import Appointment
from clients.models import Client
from messaging.gap_filler import candidates_for_day, candidates_for_gap
from saloncore.models import Salon, Service, ServiceCategory, StaffLevel
from team.models import RosterPattern, StaffMember

MON = datetime.date(2026, 11, 2)  # Monday
UTC = datetime.timezone.utc


def at(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=UTC)


class GapFillerTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.level = StaffLevel.objects.create(salon=self.salon, name="Level 1")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One", staff_level=self.level)
        self.other = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist Two", staff_level=self.level)
        RosterPattern.objects.create(
            staff_member=self.staff, weekday=0,
            start_time=datetime.time(9), end_time=datetime.time(17))
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.cut = Service.objects.create(
            category=cat, name="Haircut", service_minutes=60)
        self.long = Service.objects.create(
            category=cat, name="Full Colour", service_minutes=300)

    def _client(self, name, **kw):
        kw.setdefault("sms_opt_in", True)
        return Client.objects.create(
            salon=self.salon, first_name=name, last_name="Test", **kw)

    def _visit(self, client, days_ago, staff=None, service=None, status="completed"):
        day = MON - datetime.timedelta(days=days_ago)
        return Appointment.objects.create(
            client=client, staff_member=staff or self.staff,
            service=service or self.cut,
            start=at(day, 10), end=at(day, 11), status=status)

    def _gap(self):
        (gap,) = find_gaps(self.staff, MON)
        return gap

    def test_due_client_gets_a_draft_only(self):
        c = self._client("Due")
        self._visit(c, 60)
        (offer,) = candidates_for_gap(self.staff, self._gap())
        self.assertEqual(offer.client_id, c.pk)
        self.assertEqual(offer.days_since_last_visit, 60)
        self.assertEqual(offer.overdue_days, 18)
        self.assertEqual(offer.channel, "sms")
        self.assertIn("Stylist One", offer.draft_text)
        self.assertIn("Haircut", offer.draft_text)
        self.assertEqual(offer.as_dict()["status"], "draft")

    def test_not_yet_due_is_excluded(self):
        c = self._client("Recent")
        self._visit(c, 20)
        self.assertEqual(candidates_for_gap(self.staff, self._gap()), [])

    def test_future_booking_excludes(self):
        c = self._client("Booked")
        self._visit(c, 90)
        Appointment.objects.create(
            client=c, staff_member=self.other, service=self.cut,
            start=at(MON + datetime.timedelta(days=7), 10),
            end=at(MON + datetime.timedelta(days=7), 11))
        self.assertEqual(candidates_for_gap(self.staff, self._gap()), [])

    def test_cancelled_future_booking_does_not_exclude(self):
        c = self._client("Free")
        self._visit(c, 90)
        Appointment.objects.create(
            client=c, staff_member=self.staff, service=self.cut,
            start=at(MON + datetime.timedelta(days=7), 10),
            end=at(MON + datetime.timedelta(days=7), 11),
            status=Appointment.Status.CANCELLED)
        self.assertEqual(len(candidates_for_gap(self.staff, self._gap())), 1)

    def test_no_opt_in_no_draft(self):
        c = self._client("Quiet", sms_opt_in=False, email_opt_in=False)
        self._visit(c, 90)
        self.assertEqual(candidates_for_gap(self.staff, self._gap()), [])

    def test_email_channel_when_only_email_opted_in(self):
        c = self._client("Mailer", sms_opt_in=False, email_opt_in=True,
                         email="m@example.com")
        self._visit(c, 90)
        (offer,) = candidates_for_gap(self.staff, self._gap())
        self.assertEqual(offer.channel, "email")

    def test_other_stylists_history_does_not_count(self):
        c = self._client("Theirs")
        self._visit(c, 90, staff=self.other)
        self.assertEqual(candidates_for_gap(self.staff, self._gap()), [])

    def test_non_completed_visit_does_not_count(self):
        c = self._client("NoShow")
        self._visit(c, 90, status=Appointment.Status.NO_SHOW)
        self.assertEqual(candidates_for_gap(self.staff, self._gap()), [])

    def test_ranking_most_overdue_then_most_visits(self):
        a = self._client("Aaa"); self._visit(a, 50)
        b = self._client("Bbb"); self._visit(b, 100); self._visit(b, 100)
        offers = candidates_for_gap(self.staff, self._gap())
        self.assertEqual([o.client_id for o in offers], [b.pk, a.pk])
        self.assertEqual(offers[0].visits_with_stylist, 2)

    def test_visit_too_long_for_gap_is_skipped(self):
        c = self._client("Long")
        self._visit(c, 90, service=self.long)
        # Shrink the day: book 9-16 so the only gap is 60 minutes.
        d = self._client("Blocker")
        Appointment.objects.create(
            client=d, staff_member=self.staff, service=self.cut,
            start=at(MON, 9), end=at(MON, 16))
        (gap,) = find_gaps(self.staff, MON)
        self.assertEqual(gap.duration_minutes, 60)
        self.assertEqual(candidates_for_gap(self.staff, gap), [])

    def test_candidates_for_day_uses_find_gaps(self):
        c = self._client("Due")
        self._visit(c, 60)
        result = candidates_for_day(self.staff, MON)
        self.assertEqual(len(result), 1)
        gap, offers = result[0]
        self.assertEqual(gap.duration_minutes, 480)
        self.assertEqual([o.client_id for o in offers], [c.pk])

    def test_no_gap_no_candidates_and_none_inputs(self):
        self.assertEqual(candidates_for_gap(None, self._gap()), [])
        self.assertEqual(candidates_for_gap(self.staff, None), [])
        self.assertEqual(candidates_for_day(self.other, MON), [])
