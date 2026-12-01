"""Tests for SA-2 standing series edit semantics (bookings.standing)."""
import datetime
import io
import json
import tempfile

from django.core.management import call_command
from django.test import TestCase

from bookings.models import Appointment, StandingSeries
from bookings.standing import (
    cancel_series, create_rebook_series, generate_appointments,
    move_occurrence, propose_rebook_series,
)
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember

UTC = datetime.timezone.utc
MONDAY = datetime.date(2026, 11, 2)  # a Monday


class EditTestCase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Edit Salon", timezone="UTC")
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

    def _generated(self, count=3):
        series = self._series(occurrence_count=count)
        return series, generate_appointments(series)


class MoveOccurrenceTests(EditTestCase):
    def test_move_one_detaches_and_rest_unaffected(self):
        series, created = self._generated()
        target = created[1]
        new_start = datetime.datetime(2026, 11, 12, 14, 30, tzinfo=UTC)
        moved = move_occurrence(target, new_start)
        self.assertIsNone(moved.standing_series)
        self.assertIsNone(moved.occurrence_date)
        self.assertEqual(moved.start, new_start)
        self.assertEqual(moved.end, new_start + datetime.timedelta(minutes=45))
        others = Appointment.objects.filter(standing_series=series).order_by("start")
        self.assertEqual([a.occurrence_date for a in others],
                         [MONDAY, MONDAY + datetime.timedelta(days=14)])
        self.assertTrue(all(a.status == "booked" for a in others))
        series.refresh_from_db()
        self.assertEqual(series.skipped_dates,
                         [(MONDAY + datetime.timedelta(days=7)).isoformat()])

    def test_moved_slot_is_not_regenerated(self):
        series, created = self._generated()
        move_occurrence(created[0],
                        datetime.datetime(2026, 11, 3, 9, 0, tzinfo=UTC))
        self.assertEqual(generate_appointments(series), [])
        self.assertEqual(
            Appointment.objects.filter(occurrence_date=MONDAY).count(), 0)
        self.assertEqual(Appointment.objects.count(), 3)

    def test_move_rejects_non_series_and_terminal(self):
        plain = Appointment.objects.create(
            client=self.client, staff_member=self.staff, service=self.service,
            start=datetime.datetime(2026, 11, 2, 10, tzinfo=UTC),
            end=datetime.datetime(2026, 11, 2, 10, 45, tzinfo=UTC))
        with self.assertRaises(ValueError):
            move_occurrence(plain, datetime.datetime(2026, 11, 3, 10, tzinfo=UTC))
        _, created = self._generated()
        created[0].status = Appointment.Status.COMPLETED
        created[0].save()
        with self.assertRaises(ValueError):
            move_occurrence(created[0],
                            datetime.datetime(2026, 11, 3, 10, tzinfo=UTC))


class CancelSeriesTests(EditTestCase):
    def test_cancel_future_past_untouched(self):
        series, created = self._generated()
        past = created[0]
        past.status = Appointment.Status.COMPLETED
        past.save()
        cancelled = cancel_series(
            series, effective_date=MONDAY + datetime.timedelta(days=7))
        self.assertEqual(len(cancelled), 2)
        self.assertTrue(all(a.status == "cancelled" for a in cancelled))
        past.refresh_from_db()
        self.assertEqual(past.status, "completed")
        series.refresh_from_db()
        self.assertFalse(series.active)
        self.assertEqual(series.cancelled_on,
                         MONDAY + datetime.timedelta(days=7))
        self.assertEqual(generate_appointments(series), [])
        # Idempotent: second call cancels nothing new.
        self.assertEqual(cancel_series(
            series, effective_date=MONDAY + datetime.timedelta(days=7)), [])


class RebookPromptTests(EditTestCase):
    def _completed(self):
        return Appointment.objects.create(
            client=self.client, staff_member=self.staff, service=self.service,
            service_name="Haircut",
            start=datetime.datetime(2026, 11, 2, 10, tzinfo=UTC),
            end=datetime.datetime(2026, 11, 2, 10, 45, tzinfo=UTC),
            status=Appointment.Status.COMPLETED)

    def test_propose_from_completed(self):
        proposal = propose_rebook_series(self._completed())
        self.assertIsNone(proposal.pk)
        self.assertEqual(proposal.weekday, 0)
        self.assertEqual(proposal.start_time, datetime.time(10, 0))
        self.assertEqual(proposal.start_date,
                         MONDAY + datetime.timedelta(days=7))
        self.assertEqual(proposal.cadence, "weekly")

    def test_create_rebook_generates_future_occurrences(self):
        series = create_rebook_series(self._completed(), occurrence_count=2)
        self.assertTrue(series.pk)
        future = Appointment.objects.filter(standing_series=series)
        self.assertEqual(future.count(), 2)
        self.assertEqual(
            min(a.occurrence_date for a in future),
            MONDAY + datetime.timedelta(days=7))

    def test_rebook_rejects_non_completed(self):
        appt = self._completed()
        appt.status = Appointment.Status.BOOKED
        appt.save()
        with self.assertRaises(ValueError):
            propose_rebook_series(appt)


class EditRoundTripTests(EditTestCase):
    def test_skipped_and_cancelled_round_trip(self):
        series, created = self._generated()
        move_occurrence(created[1],
                        datetime.datetime(2026, 11, 12, 14, 30, tzinfo=UTC))
        cancel_series(series, effective_date=MONDAY + datetime.timedelta(days=14))
        fh = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        fh.close()
        call_command("export_salon_data", fh.name, stdout=io.StringIO())
        with open(fh.name, encoding="utf-8") as exported:
            data = json.load(exported)
        row = data["standing_series"][0]
        self.assertEqual(row["skipped_dates"],
                         [(MONDAY + datetime.timedelta(days=7)).isoformat()])
        self.assertEqual(row["cancelled_on"],
                         (MONDAY + datetime.timedelta(days=14)).isoformat())
        self.assertFalse(row["active"])
        StandingSeries.objects.all().delete()
        call_command("import_salon_data", fh.name, stdout=io.StringIO())
        restored = StandingSeries.objects.get()
        self.assertEqual(restored.skipped_dates, row["skipped_dates"])
        self.assertEqual(restored.cancelled_on,
                         MONDAY + datetime.timedelta(days=14))
        self.assertFalse(restored.active)
