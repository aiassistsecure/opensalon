"""Tips at the till: the sale-level tip (2026-12-01).

A tip is recorded on the sale (``Sale.tip_amount``), charged
on top of the ticket at settlement (``settlement_total``),
snapshotted onto the receipt, and never counted in
``Sale.total`` — tips are the guest's money for the stylist,
not salon revenue.
"""
from decimal import Decimal

from django.test import TestCase

from checkout.models import Sale, SaleItem
from checkout.payments import CashProvider
from checkout.receipts import render_receipt_text
from checkout.sales import (
    add_service_item,
    apply_tip,
    complete_sale,
    create_sale,
)
from saloncore.models import Salon


class TipTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon")
        self.sale = create_sale(self.salon)
        add_service_item(self.sale, Decimal("85.00"), description="Haircut")

    def test_tip_defaults_to_none_recorded(self):
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.tip, Decimal("0.00"))
        self.assertEqual(self.sale.settlement_total, Decimal("85.00"))
        self.assertEqual(self.sale.total, Decimal("85.00"))

    def test_apply_tip_records_and_replaces(self):
        apply_tip(self.sale, Decimal("10.00"))
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.tip_amount, Decimal("10.00"))
        self.assertEqual(self.sale.settlement_total, Decimal("95.00"))
        # The tip never inflates the revenue total.
        self.assertEqual(self.sale.total, Decimal("85.00"))
        apply_tip(self.sale, Decimal("12.50"))
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.tip_amount, Decimal("12.50"))

    def test_apply_tip_refuses_a_negative(self):
        with self.assertRaises(ValueError):
            apply_tip(self.sale, Decimal("-1.00"))

    def test_apply_tip_refuses_a_float(self):
        with self.assertRaises(ValueError):
            apply_tip(self.sale, 10.0)

    def test_apply_tip_refuses_a_settled_sale(self):
        complete_sale(self.sale, CashProvider())
        with self.assertRaises(ValueError):
            apply_tip(self.sale, Decimal("5.00"))

    def test_complete_sale_charges_the_tip_on_top(self):
        apply_tip(self.sale, Decimal("10.00"))
        receipt = complete_sale(self.sale, CashProvider())
        payment = self.sale.payments.get()
        self.assertEqual(payment.amount, Decimal("95.00"))
        self.assertEqual(receipt.tip_amount, Decimal("10.00"))
        text = render_receipt_text(receipt)
        self.assertIn("Total: 85.00", text)
        self.assertIn("Tip: 10.00", text)
        self.assertIn("Paid (cash): 95.00", text)

    def test_complete_sale_without_a_tip_is_unchanged(self):
        receipt = complete_sale(self.sale, CashProvider())
        self.assertEqual(self.sale.payments.get().amount, Decimal("85.00"))
        self.assertNotIn("Tip:", render_receipt_text(receipt))
