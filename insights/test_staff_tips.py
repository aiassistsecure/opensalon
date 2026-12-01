"""Tip attribution (insights.staff_tips).

A completed sale's tip follows its service work: split across
the stylists who performed the sale's services by their share
of the sale's service credit, cents-exact; a retail-only sale
gives its tip to the sale-level fallback stylist; anything
else is unattributed, never guessed.
"""
import datetime
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from bookings.models import Appointment
from checkout.models import Sale, SaleItem
from clients.models import Client
from insights.staff_tips import tips_by_staff
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember

DAY = datetime.date(2026, 11, 2)  # a Monday


class StaffTipsTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(
            name="Mint", timezone="UTC")
        self.category = ServiceCategory.objects.create(
            name="Hair", salon=self.salon)
        self.service = Service.objects.create(
            name="Cut", category=self.category, service_minutes=60)
        self.dawn = StaffMember.objects.create(
            display_name="Dawn Davalos", salon=self.salon)
        self.assistant = StaffMember.objects.create(
            display_name="Sam Herrmann", salon=self.salon)
        self.guest = Client.objects.create(
            salon=self.salon, first_name="A", last_name="Guest")

    def _sale(self, tip, lines, *, client="guest", day=DAY):
        sale = Sale.objects.create(
            salon=self.salon,
            client=self.guest if client == "guest" else None,
            status=Sale.Status.COMPLETED,
            tip_amount=Decimal(tip),
        )
        stamp = timezone.make_aware(
            datetime.datetime(day.year, day.month, day.day, 12, 0))
        Sale.objects.filter(pk=sale.pk).update(completed_at=stamp)
        for price, performer in lines:
            SaleItem.objects.create(
                sale=sale, kind=SaleItem.Kind.SERVICE,
                service=self.service, description="Cut",
                unit_price=Decimal(price), quantity=1,
                performed_by=performer)
        return sale

    def _by_name(self, rows):
        return {row.display_name: row.tips for row in rows}

    def test_single_stylist_takes_the_whole_tip(self):
        self._sale("20.00", [("100.00", self.dawn)])
        rows = tips_by_staff(self.salon, DAY, DAY)
        self.assertEqual(self._by_name(rows), {"Dawn Davalos": Decimal("20.00")})

    def test_shared_ticket_splits_by_service_credit(self):
        # The $365 case: $300 of color + $65 of cut, a $36.50 tip.
        self._sale("36.50", [("300.00", self.dawn), ("65.00", self.assistant)])
        rows = tips_by_staff(self.salon, DAY, DAY)
        self.assertEqual(
            self._by_name(rows),
            {"Dawn Davalos": Decimal("30.00"),
             "Sam Herrmann": Decimal("6.50")})

    def test_split_is_cents_exact(self):
        third = StaffMember.objects.create(
            display_name="Third Person", salon=self.salon)
        self._sale("10.00", [("100.00", self.dawn),
                             ("100.00", self.assistant),
                             ("100.00", third)])
        rows = tips_by_staff(self.salon, DAY, DAY)
        amounts = sorted(row.tips for row in rows)
        self.assertEqual(
            amounts,
            [Decimal("3.33"), Decimal("3.33"), Decimal("3.34")])
        self.assertEqual(sum(amounts), Decimal("10.00"))

    def test_retail_only_sale_tips_the_fallback_stylist(self):
        start = timezone.make_aware(datetime.datetime(2026, 11, 2, 10, 0))
        Appointment.objects.create(
            client=self.guest, staff_member=self.dawn,
            service=self.service, start=start,
            end=start + datetime.timedelta(hours=1),
            status=Appointment.Status.COMPLETED)
        sale = Sale.objects.create(
            salon=self.salon, client=self.guest,
            status=Sale.Status.COMPLETED, tip_amount=Decimal("8.00"))
        Sale.objects.filter(pk=sale.pk).update(completed_at=start)
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.PRODUCT, description="Shampoo",
            unit_price=Decimal("20.00"), quantity=1)
        rows = tips_by_staff(self.salon, DAY, DAY)
        self.assertEqual(self._by_name(rows), {"Dawn Davalos": Decimal("8.00")})

    def test_unattributable_tip_is_bucketed_not_guessed(self):
        self._sale("15.00", [("50.00", None)], client=None)
        rows = tips_by_staff(self.salon, DAY, DAY)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0].staff)
        self.assertEqual(rows[0].tips, Decimal("15.00"))

    def test_open_sales_and_other_days_do_not_count(self):
        sale = self._sale("20.00", [("100.00", self.dawn)])
        Sale.objects.filter(pk=sale.pk).update(status=Sale.Status.OPEN)
        self._sale("20.00", [("100.00", self.dawn)],
                   day=DAY + datetime.timedelta(days=7))
        self.assertEqual(tips_by_staff(self.salon, DAY, DAY), [])
