"""Tips at the till (2026-12-01): the checkout panel's tip entry.

The desk keys the guest's tip into the checkout panel; it is
recorded on the sale, charged on the chosen tender on top of
the ticket (held value never pays it), shown on the receipt,
and refused when negative or not an amount — before any sale
exists.
"""
import json as jsonlib
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from checkout.models import Sale
from webui.test_till_discounts import TillDiscountBase


class TillTipTests(TillDiscountBase):
    def test_tip_is_recorded_and_charged_on_top(self):
        appt = self._appt()
        data = self._post(appt, tip="10").json()
        self.assertTrue(data["ok"], data)
        sale = Sale.objects.get(pk=data["sale_id"])
        self.assertEqual(sale.tip_amount, Decimal("10.00"))
        self.assertEqual(sale.total, Decimal("85.00"))
        self.assertEqual(sale.payments.get().amount, Decimal("95.00"))
        self.assertEqual(data["tip_amount"], "10.00")
        self.assertEqual(data["amount_due"], "95.00")
        self.assertIn("Tip: 10.00", data["receipt_text"])
        self.assertIn("Total: 85.00", data["receipt_text"])

    def test_tip_combines_with_a_discount(self):
        appt = self._appt()
        data = self._post(
            appt,
            line_discounts={str(appt.pk): {"mode": "percent", "value": "10"}},
            tip="10",
        ).json()
        self.assertTrue(data["ok"], data)
        sale = Sale.objects.get(pk=data["sale_id"])
        self.assertEqual(sale.total, Decimal("76.50"))
        self.assertEqual(sale.payments.get().amount, Decimal("86.50"))

    def test_negative_tip_is_refused_before_any_sale(self):
        appt = self._appt()
        data = self._post(appt, tip="-5").json()
        self.assertFalse(data["ok"])
        self.assertIn("tip", data["error"])
        self.assertEqual(Sale.objects.count(), 0)

    def test_non_amount_tip_is_refused(self):
        appt = self._appt()
        data = self._post(appt, tip="lots").json()
        self.assertFalse(data["ok"])
        self.assertEqual(Sale.objects.count(), 0)

    def test_no_tip_is_the_unchanged_checkout(self):
        appt = self._appt()
        data = self._post(appt).json()
        self.assertTrue(data["ok"], data)
        sale = Sale.objects.get(pk=data["sale_id"])
        self.assertEqual(sale.tip_amount, Decimal("0.00"))
        self.assertEqual(sale.payments.get().amount, Decimal("85.00"))
        self.assertEqual(data["amount_due"], "85.00")
