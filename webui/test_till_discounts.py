"""DISC-1: till discount control in day-book checkout.

Per-line and whole-ticket discount entry (percent % or amount $)
in the checkout panel, written through the engine's existing
discount fields: ``SaleItem.discount_amount`` per line and
``checkout.sales.apply_discount`` for the ticket. Settlement
charges the net, the till answer and the receipt show the
discount taken (``Sale.discount_total``), and over-amount or
over-100% entries are refused before any sale exists.
"""
import datetime
import json as jsonlib
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from catalog.models import Product
from checkout.models import Payment, Sale
from clients.models import Client
from saloncore.models import (
    Salon, Service, ServiceCategory, ServicePrice, StaffLevel,
)
from team.models import RosterPattern, StaffMember


class TillDiscountBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint On The Avenue")
        self.level = StaffLevel.objects.create(name="Level 6", salon=self.salon)
        self.category = ServiceCategory.objects.create(name="Hair", salon=self.salon)
        self.service = Service.objects.create(
            name="Women's Haircut", category=self.category, service_minutes=60)
        ServicePrice.objects.create(
            service=self.service, staff_level=self.level, amount=Decimal("85.00"))
        self.member = StaffMember.objects.create(
            display_name="Maribel Gonzalez", salon=self.salon, staff_level=self.level)
        RosterPattern.objects.create(
            staff_member=self.member, weekday=RosterPattern.Weekday.MONDAY,
            start_time=datetime.time(9, 0), end_time=datetime.time(17, 0))
        self.person = Client.objects.create(
            salon=self.salon, first_name="Kari", last_name="Zahorik")
        self.product = Product.objects.create(
            salon=self.salon, name="Shampoo", price=Decimal("20.00"))

    def _appt(self):
        return Appointment.objects.create(
            client=self.person, staff_member=self.member, service=self.service,
            start=timezone.make_aware(datetime.datetime(2026, 11, 2, 10, 0)),
            end=timezone.make_aware(datetime.datetime(2026, 11, 2, 11, 0)),
            status="confirmed")

    def _post(self, appt, **payload):
        payload.setdefault("method", "cash")
        payload["appointment_id"] = appt.pk
        return self.client.post(
            reverse("webui:daybook_checkout"),
            data=jsonlib.dumps(payload), content_type="application/json")


class TillDiscountTests(TillDiscountBase):
    def test_percent_off_a_line(self):
        appt = self._appt()
        data = self._post(appt, line_discounts={
            str(appt.pk): {"mode": "percent", "value": "10"}}).json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["subtotal"], "85.00")
        self.assertEqual(data["discount_total"], "8.50")
        self.assertEqual(data["total"], "76.50")
        self.assertIn("Discount: -8.50", data["receipt_text"])
        self.assertIn("Total: 76.50", data["receipt_text"])
        sale = Sale.objects.get(pk=data["sale_id"])
        self.assertEqual(sale.items.get().discount_amount, Decimal("8.50"))
        self.assertEqual(sale.discount_total, Decimal("8.50"))
        self.assertEqual(sale.payments.get().amount, Decimal("76.50"))

    def test_amount_off_the_ticket(self):
        appt = self._appt()
        data = self._post(appt, ticket_discount={
            "mode": "amount", "value": "15.00"}).json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["discount_total"], "15.00")
        self.assertEqual(data["total"], "70.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        self.assertEqual(sale.discount_amount, Decimal("15.00"))
        self.assertEqual(sale.total, Decimal("70.00"))
        self.assertIn("Discount: -15.00", data["receipt_text"])

    def test_line_and_ticket_combined_reconcile_to_the_cent(self):
        appt = self._appt()
        data = self._post(
            appt,
            products=[{"product_id": self.product.pk, "qty": 1,
                       "discount": {"mode": "amount", "value": "5.00"}}],
            line_discounts={str(appt.pk): {"mode": "percent", "value": "10"}},
            ticket_discount={"mode": "percent", "value": "10"},
        ).json()
        self.assertTrue(data["ok"], data)
        # Gross 105.00; line 8.50 + product 5.00 + ticket 10% of
        # gross 10.50 = 24.00 off; net 81.00 to the cent.
        self.assertEqual(data["subtotal"], "105.00")
        self.assertEqual(data["discount_total"], "24.00")
        self.assertEqual(data["total"], "81.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        self.assertEqual(sale.subtotal - sale.discount_total, sale.total)
        self.assertEqual(sale.total, Decimal("81.00"))
        self.assertEqual(
            sum(p.amount for p in sale.payments.all()), Decimal("81.00"))
        self.assertEqual(sale.receipt.total, Decimal("81.00"))
        self.assertIn("Discount: -24.00", data["receipt_text"])

    def test_over_100_percent_line_rejected_no_sale(self):
        appt = self._appt()
        data = self._post(appt, line_discounts={
            str(appt.pk): {"mode": "percent", "value": "101"}}).json()
        self.assertFalse(data["ok"])
        self.assertEqual(Sale.objects.count(), 0)

    def test_over_amount_ticket_rejected_no_sale(self):
        appt = self._appt()
        data = self._post(appt, ticket_discount={
            "mode": "amount", "value": "85.01"}).json()
        self.assertFalse(data["ok"])
        self.assertIn("must not exceed", data["error"])
        self.assertEqual(Sale.objects.count(), 0)

    def test_combined_over_amount_rejected_no_sale(self):
        appt = self._appt()
        data = self._post(
            appt,
            line_discounts={str(appt.pk): {"mode": "amount", "value": "80.00"}},
            ticket_discount={"mode": "amount", "value": "10.00"},
        ).json()
        self.assertFalse(data["ok"])
        self.assertEqual(Sale.objects.count(), 0)

    def test_panel_carries_discount_controls(self):
        page = self.client.get(reverse("webui:daybook"))
        self.assertContains(page, 'id="coTicketMode"')
        self.assertContains(page, 'id="coTicketValue"')
        self.assertContains(page, 'id="coDiscountTotal"')
        self.assertContains(page, 'id="coSubtotal"')
