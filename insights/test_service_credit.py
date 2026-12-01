"""Tests for insights.service_credit (SE-2), incl. SE-2b acceptance."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.test import TestCase

from bookings.models import Appointment
from bookings.payroll_report import payroll_report
from checkout.models import Payment, Sale, SaleItem
from clients.models import Client
from insights.service_credit import (
    StaffServiceCredit, credit_by_staff, service_credit,
)
from insights.staff_revenue import revenue_by_staff
from saloncore.models import Salon, Service, ServiceCategory
from team.models import AttendanceRecord, StaffMember

UTC = ZoneInfo("UTC")
START, END = date(2026, 11, 2), date(2026, 11, 8)


class ServiceCreditTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example", timezone="UTC")
        self.other = Salon.objects.create(name="Other", timezone="UTC")
        self.a = StaffMember.objects.create(salon=self.salon, display_name="Alice")
        self.b = StaffMember.objects.create(salon=self.salon, display_name="Bob")
        self.client = Client.objects.create(
            salon=self.salon, first_name="Guest", last_name="One")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.cut = Service.objects.create(
            category=cat, name="Haircut", service_minutes=45)
        self.colour = Service.objects.create(
            category=cat, name="Colour", service_minutes=60)

    def _appt(self, staff, service, day_offset=0):
        start = datetime(2026, 11, 2 + day_offset, 10, tzinfo=UTC)
        return Appointment.objects.create(
            client=self.client, staff_member=staff, service=service,
            start=start, end=start + timedelta(minutes=45),
            status=Appointment.Status.BOOKED)

    def _sale(self, day_offset=0, status=Sale.Status.COMPLETED, salon=None):
        sale = Sale.objects.create(
            salon=salon or self.salon, client=self.client, status=status)
        stamp = datetime(2026, 11, 2 + day_offset, 12, tzinfo=UTC)
        Sale.objects.filter(pk=sale.pk).update(
            created_at=stamp, completed_at=stamp)
        sale.refresh_from_db()
        return sale

    def _line(self, sale, price, service, performer=None, kind=SaleItem.Kind.SERVICE,
              discount="0"):
        return SaleItem.objects.create(
            sale=sale, kind=kind, service=service, performed_by=performer,
            quantity=1, unit_price=Decimal(price),
            discount_amount=Decimal(discount))

    def _session(self, staff):
        day = datetime(2026, 11, 2, tzinfo=UTC)
        for kind, hour in (("check_in", 9), ("check_out", 17)):
            AttendanceRecord.objects.create(
                staff_member=staff, event_type=kind,
                recorded_at=day.replace(hour=hour))

    def _credits(self, report):
        return {r.display_name: r.credit for r in report.by_staff}

    # SE-2b acceptance: one guest, colour by A + cut by B, one payment.
    def test_se2b_shared_ticket_agrees_across_all_three_views(self):
        self._appt(self.a, self.colour)
        self._appt(self.b, self.cut)
        for staff in (self.a, self.b):
            self._session(staff)
        sale = self._sale()
        self._line(sale, "110.00", self.colour, performer=self.a)
        self._line(sale, "65.00", self.cut, performer=self.b)
        Payment.objects.create(
            sale=sale, method=Payment.Method.CASH,
            amount=Decimal("175.00"), status=Payment.Status.COMPLETED)

        expected = {"Alice": Decimal("110.00"), "Bob": Decimal("65.00")}
        staff_rev = {r.display_name: r.service_revenue
                     for r in revenue_by_staff(self.salon, START, END)}
        self.assertEqual(staff_rev, expected)
        payroll = payroll_report(self.salon, START, END)
        pay_rev = {r.staff_name: r.service_revenue for r in payroll.by_staff
                   if r.staff_member_id in (self.a.pk, self.b.pk)}
        self.assertEqual(pay_rev, expected)
        report = service_credit(self.salon, START, END)
        self.assertEqual(self._credits(report), expected)
        self.assertEqual(report.settled_service_subtotal, Decimal("175.00"))
        self.assertEqual(report.uncredited_service_total, Decimal("0.00"))
        self.assertTrue(report.reconciles)
        self.assertEqual(
            sum(expected.values()), report.settled_service_subtotal)
        for row in report.by_staff:
            self.assertIsInstance(row, StaffServiceCredit)
            self.assertEqual(row.performed_by_credit, row.credit)
            self.assertEqual(row.fallback_credit, Decimal("0.00"))
            self.assertEqual(row.sale_count, 1)

    def test_legacy_line_uses_fallback_and_unmatched_is_uncredited(self):
        self._appt(self.a, self.cut)  # fallback target for legacy line
        sale = self._sale()
        self._line(sale, "80.00", self.cut)  # legacy: no performed_by
        orphan = self._sale(day_offset=1)
        self._line(orphan, "30.00", self.colour)  # no appt that day
        report = service_credit(self.salon, START, END)
        self.assertEqual(self._credits(report), {"Alice": Decimal("80.00")})
        row = report.by_staff[0]
        self.assertEqual(row.fallback_credit, Decimal("80.00"))
        self.assertEqual(row.performed_by_credit, Decimal("0.00"))
        self.assertEqual(report.uncredited_service_total, Decimal("30.00"))
        self.assertEqual(report.settled_service_subtotal, Decimal("110.00"))
        self.assertTrue(report.reconciles)
        # Parity with staff_revenue's service figures.
        staff_rev = {r.display_name: r.service_revenue
                     for r in revenue_by_staff(self.salon, START, END)}
        self.assertEqual(staff_rev, {
            "Alice": Decimal("80.00"), "Unattributed": Decimal("30.00")})

    def test_discounts_count_and_non_service_lines_excluded(self):
        sale = self._sale()
        self._line(sale, "100.00", self.colour, performer=self.a,
                   discount="10.00")
        self._line(sale, "25.00", None, kind=SaleItem.Kind.PRODUCT)
        self._line(sale, "50.00", None, kind=SaleItem.Kind.SERIES)
        report = service_credit(self.salon, START, END)
        self.assertEqual(self._credits(report), {"Alice": Decimal("90.00")})
        self.assertEqual(report.settled_service_subtotal, Decimal("90.00"))
        self.assertTrue(report.reconciles)

    def test_open_voided_other_salon_and_outside_window_excluded(self):
        for status in (Sale.Status.OPEN, Sale.Status.VOIDED):
            sale = self._sale(status=status)
            self._line(sale, "999.00", self.cut, performer=self.a)
        other_sale = self._sale(salon=self.other)
        self._line(other_sale, "999.00", self.cut, performer=self.a)
        late = self._sale(day_offset=7)
        self._line(late, "999.00", self.cut, performer=self.a)
        report = service_credit(self.salon, START, END)
        self.assertEqual(report.by_staff, ())
        self.assertEqual(report.settled_service_subtotal, Decimal("0.00"))
        self.assertTrue(report.reconciles)
        self.assertEqual(credit_by_staff(self.salon, START, END), [])

    def test_empty_and_reversed_windows(self):
        empty = service_credit(self.salon, START, END)
        self.assertEqual((empty.total_credit, empty.reconciles),
                         (Decimal("0.00"), True))
        reversed_report = service_credit(self.salon, END, START)
        self.assertEqual(reversed_report.by_staff, ())
        self.assertEqual(reversed_report.settled_service_subtotal,
                         Decimal("0.00"))
        self.assertTrue(reversed_report.reconciles)

    def test_shared_sale_counts_once_per_stylist(self):
        sale = self._sale()
        self._line(sale, "40.00", self.cut, performer=self.a)
        self._line(sale, "50.00", self.colour, performer=self.a)
        self._line(sale, "20.00", self.cut, performer=self.b)
        report = service_credit(self.salon, START, END)
        by_name = {r.display_name: r for r in report.by_staff}
        self.assertEqual(by_name["Alice"].credit, Decimal("90.00"))
        self.assertEqual(by_name["Alice"].line_count, 2)
        self.assertEqual(by_name["Alice"].sale_count, 1)
        self.assertEqual(by_name["Bob"].sale_count, 1)
        self.assertTrue(report.reconciles)
