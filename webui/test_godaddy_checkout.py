"""Day-book checkout with the GoDaddy tender: the button.

Selecting GoDaddy records the sale and parks it in the awaiting
state — exact total, pending timestamp, nothing settled — and
the answer carries the amount the desk keys into the GoDaddy
Commerce app. Stock, receipts and appointment completion all wait
for the reconciler to match the charge (checkout.test_godaddy
covers the settling half).
"""
import datetime
import json as jsonlib
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from catalog.models import Product, StockMovement
from checkout.models import Payment, Sale
from webui.tests import WebuiTestBase


class GoDaddyCheckoutTests(WebuiTestBase):
    def _make_appt(self, start_hour=10, end_hour=11):
        return Appointment.objects.create(
            client=self.person,
            staff_member=self.member,
            service=self.service,
            start=timezone.make_aware(
                datetime.datetime(2026, 11, 2, start_hour, 0)
            ),
            end=timezone.make_aware(
                datetime.datetime(2026, 11, 2, end_hour, 0)
            ),
            status="confirmed",
        )

    def _post_checkout(self, payload):
        return self.client.post(
            reverse("webui:daybook_checkout"),
            data=jsonlib.dumps(payload),
            content_type="application/json",
        )

    def test_godaddy_button_parks_the_ticket_awaiting_payment(self):
        appt = self._make_appt()
        response = self._post_checkout(
            {"appointment_id": appt.pk, "method": "godaddy", "products": []}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["pending"])
        self.assertEqual(data["tender"], "godaddy")
        self.assertEqual(data["key_in_amount"], "$85")
        sale = Sale.objects.get(pk=data["sale_id"])
        self.assertEqual(sale.status, Sale.Status.OPEN)
        self.assertIsNone(sale.completed_at)
        payment = sale.payments.get()
        self.assertEqual(payment.method, Payment.Method.GODADDY)
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.assertEqual(payment.amount, Decimal("85.00"))
        self.assertIsNotNone(payment.created_at)
        # Nothing settled yet: no receipt, the visit stays open.
        self.assertFalse(hasattr(sale, "receipt"))
        appt.refresh_from_db()
        self.assertEqual(appt.status, "confirmed")

    def test_godaddy_checkout_holds_stock_until_the_charge_lands(self):
        product = Product.objects.create(
            salon=self.salon,
            name="Nutriplenish Shampoo",
            brand_name="Aveda",
            price=Decimal("30.00"),
            product_type="RETAIL",
        )
        StockMovement.objects.create(
            product=product,
            kind=StockMovement.Kind.RECEIVE,
            quantity_delta=3,
            note="opening",
        )
        appt = self._make_appt()
        response = self._post_checkout(
            {
                "appointment_id": appt.pk,
                "method": "godaddy",
                "products": [{"product_id": product.pk, "qty": 2}],
            }
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(Decimal(data["total"]), Decimal("145.00"))
        self.assertEqual(data["key_in_amount"], "$145")
        self.assertFalse(
            StockMovement.objects.filter(
                product=product, kind=StockMovement.Kind.SALE
            ).exists()
        )
        product.refresh_from_db()
        self.assertEqual(product.current_stock, 3)

    def test_checkout_modal_offers_the_godaddy_button(self):
        html = self.client.get(reverse("webui:daybook")).content.decode()
        self.assertIn('data-tender="godaddy"', html)
        self.assertIn("GoDaddy · Tap to Pay", html)

    def test_switch_settles_existing_balance_once(self):
        for method, hour in (("cash", 9), ("external", 12)):
            with self.subTest(method=method):
                appt = self._make_appt(hour, hour + 1)
                ticket = self._post_checkout({
                    "appointment_id": appt.pk, "method": "godaddy", "tip": "10",
                }).json()
                request = {"appointment_id": appt.pk, "method": method}
                recovered = self._post_checkout(request).json()
                self.assertEqual(recovered["sale_id"], ticket["sale_id"])
                self.assertEqual(recovered["key_in_amount"], "$95")
                request["switch_sale_id"] = ticket["sale_id"]
                settled = self._post_checkout(request).json()
                self.assertTrue(settled["ok"], settled)
                sale = Sale.objects.get(pk=ticket["sale_id"])
                self.assertEqual(sale.status, Sale.Status.COMPLETED)
                payment = sale.payments.get()
                self.assertEqual((payment.method, payment.status, payment.amount),
                                 (method, Payment.Status.COMPLETED, Decimal("95")))
                self.assertTrue(settled["receipt_text"])
                self.assertFalse(self._post_checkout(request).json()["ok"])

    def test_reconciled_charge_blocks_a_later_switch(self):
        from unittest.mock import Mock
        from checkout.godaddy import GoDaddyTransactionData, reconcile_godaddy

        appt = self._make_appt()
        ticket = self._post_checkout({"appointment_id": appt.pk, "method": "godaddy"}).json()
        sale = Sale.objects.get(pk=ticket["sale_id"])
        pending = sale.payments.get()
        terminal = Mock()
        terminal.list_transactions.return_value = [GoDaddyTransactionData(
            transaction_id="paid-before-switch", type="SALE", status="COMPLETED",
            amount=pending.amount, occurred_at=pending.created_at,
        )]
        reconcile_godaddy(self.salon, client=terminal)
        declined = self._post_checkout({
            "appointment_id": appt.pk, "method": "cash", "switch_sale_id": sale.pk,
        })
        self.assertFalse(declined.json()["ok"])
        self.assertEqual(sale.payments.get().method, Payment.Method.GODADDY)
