"""Tips in the payroll run (2026-12-01).

Tips pass through whole on top of the goal-gated pay: they
never count toward the goal, the commission base, or
revenue. A sale's tip is split across the stylists who
performed its services by their share of its service credit.
"""
import datetime
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from bookings.payroll_report import payroll_report
from bookings.payroll_report_export import export_payroll_report_csv
from checkout.models import Sale, SaleItem
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory
from team.models import AttendanceRecord, StaffMember

MON = datetime.date(2026, 11, 2)
SAT = datetime.date(2026, 11, 7)


class PayrollTipsTests(TestCase):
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
        # Five tracked days: the goal is $300 x min(5, 4) = $1,200.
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

    def _sale(self, price, tip, *, day=MON, performer="dawn"):
        sale = Sale.objects.create(
            salon=self.salon, client=self.guest,
            status=Sale.Status.COMPLETED, tip_amount=Decimal(tip))
        stamp = timezone.make_aware(
            datetime.datetime(day.year, day.month, day.day, 12, 0))
        Sale.objects.filter(pk=sale.pk).update(completed_at=stamp)
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.SERVICE, service=self.service,
            description="Cut", unit_price=Decimal(price), quantity=1,
            performed_by=self.dawn if performer == "dawn" else None)
        return sale

    def test_tips_pass_through_on_top_of_commission(self):
        self._sale("1200.00", "25.00")
        report = payroll_report(self.salon, MON, SAT)
        row = report.by_staff[0]
        self.assertEqual(row.service_revenue, Decimal("1200.00"))
        self.assertTrue(row.goal_met)
        # Commission is on services alone: 1200 x 43% = 516.
        self.assertEqual(row.pay_amount, Decimal("516.00"))
        self.assertEqual(row.tips, Decimal("25.00"))
        self.assertEqual(row.total_due, Decimal("541.00"))
        self.assertEqual(report.total_tips, Decimal("25.00"))
        self.assertEqual(report.total_due, Decimal("541.00"))

    def test_tips_never_move_the_goal(self):
        # $100 of services misses the goal even with a huge tip:
        # the run stays hourly and the tip still passes through.
        self._sale("100.00", "500.00")
        report = payroll_report(self.salon, MON, SAT)
        row = report.by_staff[0]
        self.assertFalse(row.goal_met)
        self.assertEqual(row.basis, "hourly")
        self.assertEqual(row.pay_amount, Decimal("600.00"))  # 40h x $15
        self.assertEqual(row.tips, Decimal("500.00"))
        self.assertEqual(row.total_due, Decimal("1100.00"))

    def test_csv_carries_tips_and_total_due(self):
        self._sale("1200.00", "25.00")
        text = export_payroll_report_csv(self.salon, MON, SAT)
        self.assertIn("tips", text.splitlines()[0])
        self.assertIn("total_due", text.splitlines()[0])
        self.assertIn("25.00", text)
        self.assertIn("541.00", text)
