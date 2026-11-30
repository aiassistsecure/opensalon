"""Gift cards at the till: the checkout.giftcards service.

Selling rings a card up on a sale (a gift_card line, an active
card, an issue row on the ledger); redeeming spends it as its
own tender through GiftCard.redeem, capped at what is due; the
liability figure is the ledger's active balances, computed —
never stored.
"""
from decimal import Decimal

from django.test import TestCase

from checkout.giftcards import (
    apply_gift_card,
    generate_code,
    outstanding_liability,
    sell_gift_card,
)
from checkout.models import (
    GiftCard,
    GiftCardTransaction,
    Payment,
    Sale,
    SaleItem,
)
from checkout.payments import CashProvider
from checkout.sales import add_service_item, complete_sale, create_sale
from saloncore.models import Salon


class GiftCardTillBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon")
        self.other = Salon.objects.create(name="Other Salon")

    def _sold_card(self, amount="100.00", salon=None, **kwargs):
        salon = salon or self.salon
        sale = create_sale(salon)
        card = sell_gift_card(sale, Decimal(amount), **kwargs)
        complete_sale(sale, CashProvider())
        return card

    def _visit_sale(self, total="85.00", salon=None):
        salon = salon or self.salon
        sale = create_sale(salon)
        add_service_item(sale, Decimal(total), description="Haircut")
        return sale


class SellGiftCardTests(GiftCardTillBase):
    def test_sell_creates_active_card_with_balance(self):
        card = self._sold_card("50.00", recipient_name="Sam")
        self.assertEqual(card.status, GiftCard.Status.ACTIVE)
        self.assertEqual(card.balance(), Decimal("50.00"))
        self.assertEqual(card.recipient_name, "Sam")
        self.assertTrue(card.code.startswith("GC-"))

    def test_sell_records_line_issue_row_and_tender(self):
        sale = create_sale(self.salon)
        card = sell_gift_card(sale, Decimal("50.00"))
        item = sale.items.get()
        self.assertEqual(item.kind, SaleItem.Kind.GIFT_CARD)
        self.assertEqual(item.unit_price, Decimal("50.00"))
        self.assertEqual(sale.total, Decimal("50.00"))
        issue = card.transactions.get()
        self.assertEqual(issue.kind, GiftCardTransaction.Kind.ISSUE)
        self.assertEqual(issue.sale, sale)
        complete_sale(sale, CashProvider())
        payment = sale.payments.get()
        self.assertEqual(payment.method, Payment.Method.CASH)
        self.assertEqual(payment.amount, Decimal("50.00"))
        self.assertEqual(sale.status, Sale.Status.COMPLETED)

    def test_generated_codes_are_unique_per_salon(self):
        codes = {generate_code(self.salon) for _ in range(20)}
        self.assertEqual(len(codes), 20)

    def test_sell_rejects_non_positive_amount(self):
        sale = create_sale(self.salon)
        with self.assertRaises(ValueError):
            sell_gift_card(sale, Decimal("0.00"))
        self.assertEqual(GiftCard.objects.count(), 0)


class RedeemGiftCardTests(GiftCardTillBase):
    def test_redeem_full_flips_card_and_records_tender(self):
        card = self._sold_card("85.00")
        sale = self._visit_sale("85.00")
        applied = apply_gift_card(sale, card, sale.total)
        self.assertEqual(applied, Decimal("85.00"))
        card.refresh_from_db()
        self.assertEqual(card.status, GiftCard.Status.REDEEMED)
        self.assertEqual(card.balance(), Decimal("0.00"))
        payment = sale.payments.get()
        self.assertEqual(payment.method, Payment.Method.GIFT_CARD)
        self.assertEqual(payment.status, Payment.Status.COMPLETED)
        self.assertEqual(payment.provider_reference, card.code)
        txn = card.transactions.get(kind=GiftCardTransaction.Kind.REDEEM)
        self.assertEqual(txn.sale, sale)

    def test_redeem_partial_leaves_balance_and_active_card(self):
        card = self._sold_card("100.00")
        sale = self._visit_sale("85.00")
        applied = apply_gift_card(sale, card, sale.total)
        self.assertEqual(applied, Decimal("85.00"))
        card.refresh_from_db()
        self.assertEqual(card.status, GiftCard.Status.ACTIVE)
        self.assertEqual(card.balance(), Decimal("15.00"))

    def test_redeem_caps_at_balance_never_over_tenders(self):
        card = self._sold_card("30.00")
        sale = self._visit_sale("85.00")
        applied = apply_gift_card(sale, card, sale.total)
        self.assertEqual(applied, Decimal("30.00"))
        self.assertEqual(card.balance(), Decimal("0.00"))

    def test_redeem_over_balance_at_the_ledger_refuses(self):
        card = self._sold_card("30.00")
        with self.assertRaises(ValueError):
            card.redeem(Decimal("30.01"))
        self.assertEqual(card.balance(), Decimal("30.00"))

    def test_apply_refuses_void_and_other_salon_cards(self):
        card = self._sold_card("30.00")
        card.status = GiftCard.Status.VOID
        card.save(update_fields=["status"])
        sale = self._visit_sale()
        with self.assertRaises(ValueError):
            apply_gift_card(sale, card, sale.total)
        foreign = self._sold_card("30.00", salon=self.other)
        with self.assertRaises(ValueError):
            apply_gift_card(sale, foreign, sale.total)
        self.assertEqual(sale.payments.count(), 0)


class LiabilityTests(GiftCardTillBase):
    def test_liability_sums_active_balances(self):
        self._sold_card("100.00")
        self._sold_card("50.00")
        self.assertEqual(
            outstanding_liability(self.salon), Decimal("150.00")
        )
        self.assertEqual(outstanding_liability(self.other), Decimal("0.00"))

    def test_liability_drops_after_redemption(self):
        card = self._sold_card("100.00")
        self._sold_card("50.00")
        sale = self._visit_sale("40.00")
        apply_gift_card(sale, card, sale.total)
        self.assertEqual(
            outstanding_liability(self.salon), Decimal("110.00")
        )

    def test_liability_ignores_void_cards(self):
        card = self._sold_card("100.00")
        card.status = GiftCard.Status.VOID
        card.save(update_fields=["status"])
        self.assertEqual(outstanding_liability(self.salon), Decimal("0.00"))
