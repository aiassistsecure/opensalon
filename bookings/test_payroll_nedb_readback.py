"""Payroll on rows that predate the payroll fields.

Mint's staff and salon rows were imported before
``daily_service_goal`` and the salon ``payroll_*`` rates
existed; schemaless NEDB reads the missing values back as
None (the ``_recorded_discount`` law). The report must read
a missing goal/rate as the field default — the box crash
this guards was ``goal * min(days, 4)`` on a None goal at
/payroll/ on 2026-12-01.
"""
import datetime
from decimal import Decimal
from types import SimpleNamespace

from django.test import TestCase
from django.utils import timezone

from bookings.payroll_report import _member_goal, payroll_report
from checkout.models import Sale, SaleItem
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory
from team.models import AttendanceRecord, StaffMember

MON = datetime.date(2026, 11, 2)
SAT = datetime.date(2026, 11, 7)


class MemberGoalTests(TestCase):
    def test_missing_goal_reads_as_the_default(self):
        member = SimpleNamespace(daily_service_goal=None)
        self.assertEqual(_member_goal(member), Decimal("300.00"))

    def test_no_member_reads_as_the_default(self):
        self.assertEqual(_member_goal(None), Decimal("300.00"))

    def test_a_set_goal_wins(self):
        member = SimpleNamespace(daily_service_goal=Decimal("250.00"))
        self.assertEqual(_member_goal(member), Decimal("250.00"))


class SalonRatesReadbackTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint", timezone="UTC")
        self.category = ServiceCategory.objects.create(
            name="Hair", salon=self.salon)
        self.service = Service.objects.create(
            name="Cut", category=self.category, service_minutes=60)
        self.dawn = StaffMember.objects.create(
            display_name="Dawn Davalos", salon=self.salon)
        self.guest = Client.objects.create(
            salon=self.salon, first_name="A", last_name="Guest")
        for offset in range(5):
            day = MON + datetime.timedelta(days=offset)
            start = timezone.make_aware(
                datetime.datetime(day.year, day.month, day.day, 9, 0))
            AttendanceRecord.objects.create(
                staff_member=self.dawn,
                event_type=AttendanceRecord.EventType.CHECK_IN,
                recorded_at=start)
            AttendanceRecord.objects.create(
                staff_member=self.dawn,
                event_type=AttendanceRecord.EventType.CHECK_OUT,
                recorded_at=start + datetime.timedelta(hours=8))
        sale = Sale.objects.create(
            salon=self.salon, client=self.guest,
            status=Sale.Status.COMPLETED)
        Sale.objects.filter(pk=sale.pk).update(completed_at=timezone.make_aware(
            datetime.datetime(2026, 11, 2, 12, 0)))
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.SERVICE, service=self.service,
            description="Cut", unit_price=Decimal("1200.00"), quantity=1,
            performed_by=self.dawn)

    def test_missing_salon_rates_fall_back_to_defaults(self):
        # Simulate the NEDB read-back on the passed salon row:
        # the payroll fields come back None.
        self.salon.payroll_commission_rate = None
        self.salon.payroll_fallback_hourly_rate = None
        report = payroll_report(self.salon, MON, SAT)
        row = report.by_staff[0]
        self.assertTrue(row.goal_met)
        self.assertEqual(row.commission_rate, Decimal("0.4300"))
        # 1200 x 43% at the default rate — no crash, correct pay.
        self.assertEqual(row.pay_amount, Decimal("516.00"))
        self.assertEqual(report.commission_rate, Decimal("0.4300"))
        self.assertEqual(report.fallback_hourly_rate, Decimal("15.00"))
