"""Gift cards at the till, through the web surfaces.

Selling happens on the POS page (a one-line sale settled by the
purchaser's tender); redeeming happens inside day book
checkout, where the card is one more held-value tender beside
deposits — looked up salon-scoped, refused cleanly when the
code is foreign or the card is spent, applied up to what is
due. Insights carries the outstanding liability.
"""
import datetime
import json as jsonlib
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from checkout.giftcards import sell_gift_card
from checkout.models import GiftCard, Payment, Sale
from checkout.payments import CashProvider
from checkout.sales import complete_sale, create_sale
from clients.models import Client
from saloncore.models import (
    Salon,
    Service,
    ServiceCategory,
    ServicePrice,
    StaffLevel,
)
from team.models import RosterPattern, StaffMember


class GiftCardTillWebBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint On The Avenue")
        self.level = StaffLevel.objects.create(name="Level 6", salon=self.salon)
        self.category = ServiceCategory.objects.create(
            name="Hair", salon=self.salon
        )
        self.service = Service.objects.create(
            name="Women's Haircut", category=self.category,
            service_minutes=60,
        )
        ServicePrice.objects.create(
            service=self.service, staff_level=self.level,
            amount=Decimal("85.00"),
        )
        self.member = StaffMember.objects.create(
            display_name="Maribel Gonzalez", salon=self.salon,
            staff_level=self.level,
        )
        # 2026-11-02 is a Monday.
        RosterPattern.objects.create(
            staff_member=self.member,
            weekday=RosterPattern.Weekday.MONDAY,
            start_time=datetime.time(9, 0),
            end_time=datetime.time(17, 0),
        )
        self.person = Client.objects.create(
            salon=self.salon, first_name="Kari", last_name="Zahorik",
        )

    def _make_appt(self):
        return Appointment.objects.create(
            client=self.person,
            staff_member=self.member,
            service=self.service,
            start=timezone.make_aware(
                datetime.datetime(2026, 11, 2, 10, 0)
            ),
            end=timezone.make_aware(
                datetime.datetime(2026, 11, 2, 11, 0)
            ),
            status="confirmed",
        )

    def _card(self, amount="85.00", salon=None, code=None):
        salon = salon or self.salon
        sale = create_sale(salon)
        card = sell_gift_card(
            sale, Decimal(amount), code=code or ""
        )
        complete_sale(sale, CashProvider())
        return card

    def _post_checkout(self, appt, **payload):
        payload.setdefault("method", "cash")
        payload["appointment_id"] = appt.pk
        return self.client.post(
            reverse("webui:daybook_checkout"),
            data=jsonlib.dumps(payload),
            content_type="application/json",
        )


class PosSellTests(GiftCardTillWebBase):
    def test_pos_sells_an_active_card_and_shows_its_code(self):
        response = self.client.post(
            reverse("webui:pos"),
            {
                "action": "gift_card_sale",
                "amount": "50.00",
                "recipient": "Sam",
                "tender": "cash",
            },
        )
        self.assertEqual(response.status_code, 302)
        card = GiftCard.objects.get(salon=self.salon)
        self.assertEqual(card.status, GiftCard.Status.ACTIVE)
        self.assertEqual(card.balance(), Decimal("50.00"))
        self.assertEqual(card.recipient_name, "Sam")
        sale = card.transactions.get().sale
        self.assertEqual(sale.status, Sale.Status.COMPLETED)
        page = self.client.get(reverse("webui:pos"))
        self.assertContains(page, card.code)
        self.assertContains(page, "Gift cards")


class CheckoutRedeemTests(GiftCardTillWebBase):
    def test_card_covering_the_visit_settles_it_alone(self):
        appt = self._make_appt()
        card = self._card("85.00")
        response = self._post_checkout(appt, gift_card_code=card.code)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["gift_card_applied"], "85.00")
        self.assertEqual(data["amount_due"], "0.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        payments = list(sale.payments.all())
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0].method, Payment.Method.GIFT_CARD)
        card.refresh_from_db()
        self.assertEqual(card.status, GiftCard.Status.REDEEMED)
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.Status.COMPLETED)

    def test_card_part_paying_leaves_the_rest_to_the_tender(self):
        appt = self._make_appt()
        card = self._card("30.00")
        response = self._post_checkout(appt, gift_card_code=card.code)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["gift_card_applied"], "30.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        by_method = {p.method: p.amount for p in sale.payments.all()}
        self.assertEqual(by_method[Payment.Method.GIFT_CARD], Decimal("30.00"))
        self.assertEqual(by_method[Payment.Method.CASH], Decimal("55.00"))
        card.refresh_from_db()
        self.assertEqual(card.status, GiftCard.Status.REDEEMED)

    def test_card_worth_more_than_the_visit_keeps_its_balance(self):
        appt = self._make_appt()
        card = self._card("100.00")
        response = self._post_checkout(appt, gift_card_code=card.code)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["gift_card_applied"], "85.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        self.assertEqual(sale.payments.count(), 1)
        card.refresh_from_db()
        self.assertEqual(card.status, GiftCard.Status.ACTIVE)
        self.assertEqual(card.balance(), Decimal("15.00"))

    def test_other_salons_card_is_refused_cleanly(self):
        appt = self._make_appt()
        other = Salon.objects.create(name="Other Salon")
        foreign = self._card("85.00", salon=other, code="GC-FOREIGN1")
        response = self._post_checkout(appt, gift_card_code=foreign.code)
        self.assertEqual(response.status_code, 400)
        self.assertIn("no gift card", response.json()["error"])
        appt.refresh_from_db()
        self.assertNotEqual(appt.status, Appointment.Status.COMPLETED)
        self.assertEqual(foreign.balance(), Decimal("85.00"))

    def test_spent_card_and_unknown_code_are_refused(self):
        appt = self._make_appt()
        card = self._card("85.00")
        card.redeem(Decimal("85.00"))
        response = self._post_checkout(appt, gift_card_code=card.code)
        self.assertEqual(response.status_code, 400)
        self.assertIn("not active", response.json()["error"])
        response = self._post_checkout(appt, gift_card_code="GC-NOPE")
        self.assertEqual(response.status_code, 400)
        self.assertIn("no gift card", response.json()["error"])


class LookupTests(GiftCardTillWebBase):
    def test_lookup_reports_balance(self):
        card = self._card("85.00")
        response = self.client.get(
            reverse("webui:daybook_gift_card"), {"code": card.code}
        )
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["balance"], "85.00")
        self.assertEqual(data["status"], "active")

    def test_lookup_unknown_code_is_a_clean_miss(self):
        response = self.client.get(
            reverse("webui:daybook_gift_card"), {"code": "GC-NOPE"}
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(response.json()["ok"])


class InsightsLiabilityTests(GiftCardTillWebBase):
    def test_liability_shows_and_drops_after_redemption(self):
        self._card("100.00")
        self._card("50.00")
        page = self.client.get(reverse("webui:insights"))
        self.assertContains(page, "Gift cards outstanding")
        self.assertContains(page, "$150")
        appt = self._make_appt()
        card = GiftCard.objects.get(
            salon=self.salon, initial_amount=Decimal("100.00")
        )
        response = self._post_checkout(appt, gift_card_code=card.code)
        self.assertTrue(response.json()["ok"])
        page = self.client.get(reverse("webui:insights"))
        self.assertContains(page, "$65")
