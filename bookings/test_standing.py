"""Tests for SA-1 standing appointment series (bookings.standing)."""
import datetime
import io
import json
import tempfile

from django.core.management import call_command
from django.test import TestCase

from bookings.models import Appointment, StandingSeries
from bookings.standing import generate_appointments, occurrence_dates
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember

UTC = datetime.timezone.utc
MONDAY = datetime.date(2026, 11, 2)  # a Monday


class StandingTestCase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Standing Salon", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        self.client = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Guest")
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=category, name="Haircut", service_minutes=45)

    def _series(self, **kw):
        kw.setdefault("client", self.client)
        kw.setdefault("staff_member", self.staff)
        kw.setdefault("service", self.service)
        kw.setdefault("weekday", 0)
        kw.setdefault("start_time", datetime.time(10, 0))
        kw.setdefault("start_date", MONDAY)
        return StandingSeries.objects.create(**kw)


class CadenceTests(StandingTestCase):
    def test_weekly_dates(self):
        series = self._series(cadence="weekly")
        self.assertEqual(series.interval_weeks, 1)
        dates = occurrence_dates(series, through=MONDAY + datetime.timedelta(days=20))
        self.assertEqual(dates, [MONDAY + datetime.timedelta(days=7 * i)
                                 for i in range(3)])

    def test_fortnightly_and_every_n(self):
        fortnight = self._series(cadence="fortnightly")
        self.assertEqual(fortnight.interval_weeks, 2)
        self.assertEqual(
            occurrence_dates(fortnight, through=MONDAY + datetime.timedelta(days=30)),
            [MONDAY, MONDAY + datetime.timedelta(days=14),
             MONDAY + datetime.timedelta(days=28)])
        tri = self._series(cadence="every_n_weeks", interval_weeks=3)
        self.assertEqual(tri.interval_weeks, 3)
        self.assertEqual(
            occurrence_dates(tri, through=MONDAY + datetime.timedelta(days=30)),
            [MONDAY, MONDAY + datetime.timedelta(days=21)])

    def test_start_date_aligns_to_weekday_and_bounds(self):
        # Starts Wednesday but weekday is Monday: first is next Monday.
        series = self._series(start_date=MONDAY + datetime.timedelta(days=2),
                              occurrence_count=2)
        self.assertEqual(occurrence_dates(series),
                         [MONDAY + datetime.timedelta(days=7),
                          MONDAY + datetime.timedelta(days=14)])
        ended = self._series(end_date=MONDAY + datetime.timedelta(days=7))
        self.assertEqual(occurrence_dates(ended),
                         [MONDAY, MONDAY + datetime.timedelta(days=7)])


class GenerationTests(StandingTestCase):
    def test_generation_creates_linked_appointments(self):
        series = self._series(occurrence_count=3)
        created = generate_appointments(series)
        self.assertEqual(len(created), 3)
        first = created[0]
        self.assertEqual(first.standing_series, series)
        self.assertEqual(first.occurrence_date, MONDAY)
        self.assertEqual(first.start, datetime.datetime(2026, 11, 2, 10, tzinfo=UTC))
        self.assertEqual(first.end, datetime.datetime(2026, 11, 2, 10, 45, tzinfo=UTC))
        self.assertEqual(first.service_name, "Haircut")

    def test_generation_is_idempotent(self):
        series = self._series(occurrence_count=3)
        generate_appointments(series)
        self.assertEqual(generate_appointments(series), [])
        self.assertEqual(Appointment.objects.count(), 3)
        # A cancelled occurrence is not resurrected.
        appt = Appointment.objects.first()
        appt.status = Appointment.Status.CANCELLED
        appt.save()
        self.assertEqual(generate_appointments(series), [])
        self.assertEqual(Appointment.objects.count(), 3)

    def test_inactive_series_generates_nothing(self):
        series = self._series(active=False, occurrence_count=3)
        self.assertEqual(generate_appointments(series), [])


class SalonDataRoundTripTests(StandingTestCase):
    def test_series_survives_export_import(self):
        self._series(cadence="every_n_weeks", interval_weeks=3,
                     occurrence_count=4, end_date=None)
        fh = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        fh.close()
        call_command("export_salon_data", fh.name, stdout=io.StringIO())
        with open(fh.name, encoding="utf-8") as exported:
            data = json.load(exported)
        self.assertEqual(len(data["standing_series"]), 1)
        row = data["standing_series"][0]
        self.assertEqual(row["cadence"], "every_n_weeks")
        self.assertEqual(row["interval_weeks"], 3)
        self.assertEqual(row["weekday"], 0)
        self.assertEqual(row["start_time"], "10:00:00")
        self.assertEqual(row["occurrence_count"], 4)

        StandingSeries.objects.all().delete()
        call_command("import_salon_data", fh.name, stdout=io.StringIO())
        restored = StandingSeries.objects.get()
        self.assertEqual(restored.cadence, "every_n_weeks")
        self.assertEqual(restored.interval_weeks, 3)
        self.assertEqual(restored.client, self.client)
        self.assertEqual(restored.staff_member, self.staff)
        self.assertEqual(restored.service, self.service)
        self.assertEqual(restored.occurrence_count, 4)
        self.assertTrue(restored.active)
