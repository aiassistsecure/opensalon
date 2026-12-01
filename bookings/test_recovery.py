"""Tests for SR-1 service recovery & redos (bookings.recovery)."""
import datetime
import io
import json
import tempfile

from django.core.management import call_command
from django.test import TestCase

from bookings.models import Appointment, AppointmentNote
from bookings.recovery import recovery_context
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember

DAY = datetime.date(2026, 11, 2)
UTC = datetime.timezone.utc
PROMISE = "Free redo within two weeks with the same stylist."


def at(day, hour):
    return datetime.datetime.combine(day, datetime.time(hour), tzinfo=UTC)


class RecoveryTestCase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Recovery Salon", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        self.client = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Guest")
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=category, name="Haircut", service_minutes=45)
        self.original = Appointment.objects.create(
            client=self.client, staff_member=self.staff,
            service=self.service, external_id="orig-1",
            start=at(DAY, 10), end=at(DAY, 11))
        self.corrective = Appointment.objects.create(
            client=self.client, staff_member=self.staff,
            service=self.service, external_id="corr-1",
            start=at(DAY + datetime.timedelta(days=7), 10),
            end=at(DAY + datetime.timedelta(days=7), 11),
            corrective_of=self.original, recovery_promise=PROMISE)

    def _appt(self, **kw):
        kw.setdefault("client", self.client)
        kw.setdefault("staff_member", self.staff)
        kw.setdefault("service", self.service)
        kw.setdefault("start", at(DAY, 14))
        kw.setdefault("end", at(DAY, 15))
        return Appointment.objects.create(**kw)


class ModelTests(RecoveryTestCase):
    def test_link_creation_and_reverse_relation(self):
        self.corrective.refresh_from_db()
        self.assertEqual(self.corrective.corrective_of, self.original)
        self.assertEqual(
            list(self.original.corrective_appointments.all()),
            [self.corrective])

    def test_promise_round_trip_and_defaults(self):
        self.corrective.refresh_from_db()
        self.assertEqual(self.corrective.recovery_promise, PROMISE)
        plain = self._appt()
        self.assertIsNone(plain.corrective_of)
        self.assertEqual(plain.recovery_promise, "")

    def test_deleting_original_nulls_the_link(self):
        self.original.delete()
        self.corrective.refresh_from_db()
        self.assertIsNone(self.corrective.corrective_of)


class RecoveryContextTests(RecoveryTestCase):
    def test_original_notes_surface(self):
        AppointmentNote.objects.create(
            appointment=self.original, body="Colour ran too dark.",
            author_name="Front Desk")
        AppointmentNote.objects.create(
            appointment=self.corrective, body="Corrective visit note.")
        AppointmentNote.objects.create(
            appointment=self._appt(), body="Unrelated note.")
        ctx = recovery_context(self.corrective)
        self.assertTrue(ctx["is_recovery"])
        self.assertEqual(ctx["original"], self.original)
        self.assertEqual(ctx["recovery_promise"], PROMISE)
        self.assertEqual(
            [n.body for n in ctx["original_notes"]],
            ["Colour ran too dark."])

    def test_non_corrective_returns_empty_context(self):
        plain = self._appt(recovery_promise="stray text")
        ctx = recovery_context(plain)
        self.assertFalse(ctx["is_recovery"])
        self.assertIsNone(ctx["original"])
        self.assertEqual(ctx["original_notes"], [])
        self.assertEqual(ctx["recovery_promise"], "")
        self.assertEqual(recovery_context(None)["original_notes"], [])


class SalonDataRoundTripTests(RecoveryTestCase):
    def test_recovery_fields_survive_export_import(self):
        fh = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        fh.close()
        call_command("export_salon_data", fh.name, stdout=io.StringIO())
        with open(fh.name, encoding="utf-8") as exported:
            data = json.load(exported)
        row = {r["external_id"]: r for r in data["appointments"]}["corr-1"]
        self.assertEqual(row["corrective_of_id"], self.original.pk)
        self.assertEqual(row["corrective_of_external_id"], "orig-1")
        self.assertEqual(row["recovery_promise"], PROMISE)

        Appointment.objects.all().delete()
        call_command("import_salon_data", fh.name, stdout=io.StringIO())
        restored = Appointment.objects.get(external_id="corr-1")
        self.assertEqual(restored.recovery_promise, PROMISE)
        self.assertIsNotNone(restored.corrective_of)
        self.assertEqual(restored.corrective_of.external_id, "orig-1")
