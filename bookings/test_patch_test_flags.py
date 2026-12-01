"""DF-2 tests: advisory patch-test flags. Synthetic records only."""
import io
import json
import tempfile
from datetime import date, datetime, time, timedelta, timezone as dt_tz

from django.core.management import call_command
from django.test import TestCase

from bookings.daybook import blocks_for_day
from bookings.models import Appointment
from bookings.patch_test import (
    REASON_EXPIRED, REASON_MISSING,
    appointment_patch_test_flag, patch_test_flags_for,
)
from clients.models import Client, PatchTestRecord
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember

DAY = date(2026, 6, 15)


def _appt(client, staff, service, day=DAY):
    start = datetime.combine(day, time(10, 0), tzinfo=dt_tz.utc)
    return Appointment.objects.create(
        client=client, staff_member=staff, service=service,
        start=start, end=start + timedelta(hours=1))


class PatchTestFlagTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="DF2 Salon")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Colour")
        self.colour = Service.objects.create(
            category=cat, name="Full Colour", service_minutes=60,
            requires_patch_test=True)
        self.cut = Service.objects.create(
            category=cat, name="Cut", service_minutes=30)
        self.client = Client.objects.create(
            salon=self.salon, first_name="Ada", last_name="Example")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Sam Stylist")

    def test_expired_record_flags(self):
        PatchTestRecord.objects.create(
            client=self.client, performed_on=date(2025, 1, 1),
            result="negative", expires_on=date(2025, 7, 1))
        appt = _appt(self.client, self.staff, self.colour)
        flag = appointment_patch_test_flag(appt)
        self.assertIsNotNone(flag)
        self.assertEqual(flag.reason, REASON_EXPIRED)
        self.assertEqual(flag.latest_expires_on, date(2025, 7, 1))
        self.assertTrue(flag.as_dict()["advisory_only"])

    def test_valid_record_does_not_flag(self):
        PatchTestRecord.objects.create(
            client=self.client, performed_on=date(2026, 1, 1),
            result="negative", expires_on=date(2026, 12, 1))
        appt = _appt(self.client, self.staff, self.colour)
        self.assertIsNone(appointment_patch_test_flag(appt))

    def test_non_color_service_does_not_flag(self):
        appt = _appt(self.client, self.staff, self.cut)
        self.assertIsNone(appointment_patch_test_flag(appt))

    def test_no_record_flags_missing(self):
        appt = _appt(self.client, self.staff, self.colour)
        flag = appointment_patch_test_flag(appt)
        self.assertIsNotNone(flag)
        self.assertEqual(flag.reason, REASON_MISSING)

    def test_bulk_and_daybook_block_carry_flag(self):
        colour_appt = _appt(self.client, self.staff, self.colour)
        cut_appt = _appt(self.client, self.staff, self.cut)
        flags = patch_test_flags_for([colour_appt, cut_appt])
        self.assertEqual(list(flags), [colour_appt.pk])
        columns = blocks_for_day(self.salon, DAY)
        blocks = {b.appointment_id: b for c in columns for b in c.blocks}
        self.assertTrue(blocks[colour_appt.pk].patch_test_flag)
        self.assertEqual(blocks[colour_appt.pk].patch_test_reason, "missing")
        self.assertFalse(blocks[cut_appt.pk].patch_test_flag)

    def test_booking_never_blocked(self):
        # Advisory only: creating the appointment itself succeeds
        # with no patch test on file (setUp path proves it again).
        appt = _appt(self.client, self.staff, self.colour)
        self.assertEqual(appt.status, Appointment.Status.BOOKED)


class PatchTestExportRoundTripTests(TestCase):
    def test_requires_patch_test_round_trip(self):
        salon = Salon.objects.create(name="RT Salon")
        cat = ServiceCategory.objects.create(salon=salon, name="Colour")
        Service.objects.create(
            category=cat, name="Tint", service_minutes=45,
            requires_patch_test=True)
        Service.objects.create(
            category=cat, name="Trim", service_minutes=20)
        fh = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        fh.close()
        call_command("export_salon_data", fh.name, stdout=io.StringIO())
        with open(fh.name, encoding="utf-8") as f:
            data = json.load(f)
        by_name = {s["name"]: s for s in data["services"]}
        self.assertTrue(by_name["Tint"]["requires_patch_test"])
        self.assertFalse(by_name["Trim"]["requires_patch_test"])
        Salon.objects.all().delete()
        call_command("import_salon_data", fh.name, stdout=io.StringIO())
        self.assertTrue(Service.objects.get(name="Tint").requires_patch_test)
        self.assertFalse(Service.objects.get(name="Trim").requires_patch_test)
