"""Tests for the goal-gated payroll report export + command.

CSV (default) must be byte-identical to the service's export;
JSON must parse and equal payroll_report_rows for the same
arguments. Fixtures are tiny synthetic records.
"""
import datetime
import io
import json
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase

from bookings.models import Appointment
from bookings.payroll_report_export import (
    PAYROLL_REPORT_EXPORT_FIELDNAMES, export_payroll_report_csv,
    payroll_report_rows)
from checkout.models import Sale, SaleItem
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory
from team.models import AttendanceRecord, StaffMember
from team.update_staff_member import update_staff_member

MON = datetime.date(2026, 11, 2)
SUN = datetime.date(2026, 11, 8)
UTC = datetime.timezone.utc


def at(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=UTC)


class PayrollReportExportTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint", timezone="UTC")
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.cut = Service.objects.create(
            category=category, name="Haircut", service_minutes=45)
        self.client = Client.objects.create(
            salon=self.salon, first_name="Guest", last_name="One")
        self.dawn = StaffMember.objects.create(
            salon=self.salon, display_name="Dawn Davalos")
        for offset in range(5):
            when = MON + datetime.timedelta(days=offset)
            AttendanceRecord.objects.create(
                staff_member=self.dawn, event_type="check_in",
                recorded_at=at(when, 9))
            AttendanceRecord.objects.create(
                staff_member=self.dawn, event_type="check_out",
                recorded_at=at(when, 17))
        start = at(MON + datetime.timedelta(days=2), 10)
        Appointment.objects.create(
            client=self.client, staff_member=self.dawn, service=self.cut,
            start=start, end=start + datetime.timedelta(minutes=45),
            status=Appointment.Status.BOOKED)
        sale = Sale.objects.create(
            salon=self.salon, client=self.client, status=Sale.Status.COMPLETED)
        stamp = at(MON + datetime.timedelta(days=2), 12)
        Sale.objects.filter(pk=sale.pk).update(
            created_at=stamp, completed_at=stamp)
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.SERVICE, quantity=1,
            unit_price=Decimal("1500.00"), service=self.cut)

    def test_rows_carry_the_pay_decision(self):
        rows = payroll_report_rows(self.salon, MON, SUN)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["staff_name"], "Dawn Davalos")
        self.assertEqual(row["period_goal"], "1200.00")
        self.assertEqual(row["goal_met"], "yes")
        self.assertEqual(row["basis"], "commission")
        self.assertEqual(row["pay_amount"], "645.00")
        self.assertEqual(row["commission_rate"], "0.4300")
        self.assertEqual(row["fallback_hourly_rate"], "15.00")
        self.assertEqual(row["flags"], "")

    def test_rows_carry_stylist_override_rates(self):
        update_staff_member(self.salon, self.dawn,
                            payroll_commission_rate="0.5000")
        rows = payroll_report_rows(self.salon, MON, SUN)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["commission_rate"], "0.5000")
        self.assertEqual(row["fallback_hourly_rate"], "15.00")
        self.assertEqual(row["pay_amount"], "750.00")  # 50% of $1,500

    def test_csv_header_and_row(self):
        text = export_payroll_report_csv(self.salon, MON, SUN)
        lines = text.splitlines()
        self.assertEqual(lines[0], ",".join(PAYROLL_REPORT_EXPORT_FIELDNAMES))
        self.assertEqual(len(lines), 2)
        self.assertIn("Dawn Davalos", lines[1])
        self.assertIn("commission", lines[1])
        self.assertIn("645.00", lines[1])

    def test_command_default_csv_matches_service(self):
        out = io.StringIO()
        call_command("export_payroll_report", salon_id=self.salon.pk,
                     start_date=MON, end_date=SUN, stdout=out)
        self.assertEqual(
            out.getvalue(), export_payroll_report_csv(self.salon, MON, SUN))

    def test_command_json_matches_rows(self):
        out = io.StringIO()
        call_command("export_payroll_report", salon_id=self.salon.pk,
                     start_date=MON, end_date=SUN, format="json", stdout=out)
        self.assertEqual(json.loads(out.getvalue()),
                         payroll_report_rows(self.salon, MON, SUN))
