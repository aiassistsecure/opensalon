"""Day book checkout with held deposits on the visit.

A deposit is value already paid: checkout settles it as its own
tender and charges only what is still due — in cash, in full
when the deposit covers the visit, and on the GoDaddy route,
where the ticket awaits only the remainder and the deposit
applies when the charge lands. The rail payload carries the
on-file figure so the card can show it before the till opens.
"""
import datetime
import json as jsonlib
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from checkout.models import Deposit, Payment, Sale
from clients.models import Client
from saloncore.models import (
    Salon,
    Service,
    ServiceCategory,
    ServicePrice,
    StaffLevel,
)
from team.models import RosterPattern, StaffMember


class CheckoutDepositBase(TestCase):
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

    def _deposit(self, appt, amount="30.00", ref="txn-1"):
        return Deposit.objects.create(
            salon=self.salon,
            client=self.person,
            appointment=appt,
            amount=Decimal(amount),
            external_reference=ref,
            description="Online Booking Deposit (Women's Haircut)",
            purchased_at=timezone.make_aware(
                datetime.datetime(2026, 10, 21, 0, 0)
            ),
        )

    def _post_checkout(self, appt, method="cash"):
        return self.client.post(
            reverse("webui:daybook_checkout"),
            data=jsonlib.dumps(
                {"appointment_id": appt.pk, "method": method, "products": []}
            ),
            content_type="application/json",
        )


class CheckoutDepositTests(CheckoutDepositBase):
    def test_cash_checkout_applies_the_deposit_and_charges_the_rest(self):
        appt = self._make_appt()
        deposit = self._deposit(appt, "30.00")
        response = self._post_checkout(appt)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["total"], "85.00")
        self.assertEqual(data["deposit_applied"], "30.00")
        self.assertEqual(data["amount_due"], "55.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        self.assertEqual(sale.status, Sale.Status.COMPLETED)
        by_method = {p.method: p for p in sale.payments.all()}
        self.assertEqual(by_method["deposit"].amount, Decimal("30.00"))
        self.assertEqual(
            by_method["deposit"].provider_reference, "deposit:txn-1"
        )
        self.assertEqual(by_method["cash"].amount, Decimal("55.00"))
        tender = {(t["method"], t["amount"]) for t in sale.receipt.tender}
        self.assertEqual(tender, {("deposit", "30.00"), ("cash", "55.00")})
        self.assertIn("Paid (deposit): 30.00", data["receipt_text"])
        deposit.refresh_from_db()
        self.assertEqual(deposit.status, Deposit.Status.APPLIED)
        appt.refresh_from_db()
        self.assertEqual(appt.status, "completed")

    def test_deposit_covering_the_visit_settles_with_no_till_payment(self):
        appt = self._make_appt()
        self._deposit(appt, "85.00")
        response = self._post_checkout(appt)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["deposit_applied"], "85.00")
        self.assertEqual(data["amount_due"], "0.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        self.assertEqual(sale.status, Sale.Status.COMPLETED)
        payments = list(sale.payments.all())
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0].method, "deposit")

    def test_the_deposit_is_consumed_exactly_once(self):
        appt = self._make_appt()
        deposit = self._deposit(appt, "30.00")
        first = self._post_checkout(appt)
        self.assertEqual(first.status_code, 200)
        again = self._post_checkout(appt)
        self.assertEqual(again.status_code, 400)
        deposit.refresh_from_db()
        self.assertEqual(deposit.applications.count(), 1)
        self.assertEqual(
            Payment.objects.filter(method="deposit").count(), 1
        )

    def test_a_deposit_on_any_part_of_the_visit_applies(self):
        first = self._make_appt(10, 11)
        second = self._make_appt(11, 12)
        self._deposit(second, "30.00")
        response = self._post_checkout(first)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["total"], "170.00")
        self.assertEqual(data["deposit_applied"], "30.00")
        self.assertEqual(data["amount_due"], "140.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        cash = sale.payments.get(method="cash")
        self.assertEqual(cash.amount, Decimal("140.00"))

    def test_checkout_without_a_deposit_is_unchanged(self):
        appt = self._make_appt()
        response = self._post_checkout(appt)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["deposit_applied"], "0.00")
        self.assertEqual(data["amount_due"], "85.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        payment = sale.payments.get()
        self.assertEqual(payment.method, "cash")
        self.assertEqual(payment.amount, Decimal("85.00"))


class GoDaddyDepositCheckoutTests(CheckoutDepositBase):
    def test_ticket_awaits_only_the_remainder_and_settles_the_deposit(self):
        from checkout.godaddy import (
            GoDaddyTransactionData,
            reconcile_godaddy,
        )

        class FakeClient:
            def __init__(self, transactions):
                self._transactions = transactions

            def list_transactions(self):
                return list(self._transactions)

        appt = self._make_appt()
        deposit = self._deposit(appt, "30.00")
        response = self._post_checkout(appt, method="godaddy")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["pending"])
        # The desk keys in only what is still due.
        self.assertEqual(data["key_in_amount"], "$55")
        self.assertEqual(data["amount_due"], "55.00")
        self.assertEqual(data["deposit_held"], "30.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        pending = sale.payments.get(method="godaddy")
        self.assertEqual(pending.amount, Decimal("55.00"))
        self.assertEqual(pending.status, "pending")
        # The deposit is reserved, not yet applied.
        deposit.refresh_from_db()
        self.assertEqual(deposit.status, Deposit.Status.HELD)
        self.assertEqual(deposit.reserved_amount(), Decimal("30.00"))
        self.assertEqual(deposit.settled_amount(), Decimal("0.00"))
        appt.refresh_from_db()
        self.assertEqual(appt.status, "confirmed")

        charge = GoDaddyTransactionData(
            transaction_id="gd-txn-1",
            type="AUTHORIZE",
            status="COMPLETED",
            amount=Decimal("55.00"),
            occurred_at=timezone.now(),
            entry_method="CL_ICC",
        )
        report = reconcile_godaddy(
            self.salon,
            client=FakeClient([charge]),
            window=datetime.timedelta(minutes=30),
        )
        self.assertEqual(len(report.matched), 1)
        sale.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.COMPLETED)
        by_method = {p.method: p.amount for p in sale.payments.all()}
        self.assertEqual(
            by_method, {"godaddy": Decimal("55.00"),
                        "deposit": Decimal("30.00")}
        )
        deposit.refresh_from_db()
        self.assertEqual(deposit.status, Deposit.Status.APPLIED)
        # Note: the settled ticket does not complete the visit's
        # appointments — finalize_sale has no appointment link to
        # reach them by. That gap predates deposits (it applies to
        # every GoDaddy ticket) and is flagged in the build report.


class RailDepositTests(CheckoutDepositBase):
    def test_rail_payload_shows_the_deposit_on_file(self):
        appt = self._make_appt()
        self._deposit(appt, "30.00")
        response = self.client.get(
            reverse("webui:daybook"), {"date": "2026-11-02"}
        )
        payload = response.context["rail_data"][appt.pk]
        self.assertEqual(payload["deposit_held"], "30.00")
        self.assertEqual(payload["deposit_held_label"], "$30")
        self.assertEqual(payload["due_after_deposit_label"], "$55")

    def test_rail_payload_without_a_deposit_stays_blank(self):
        appt = self._make_appt()
        response = self.client.get(
            reverse("webui:daybook"), {"date": "2026-11-02"}
        )
        payload = response.context["rail_data"][appt.pk]
        self.assertEqual(payload["deposit_held"], "")
        self.assertEqual(payload["deposit_held_label"], "")
        self.assertEqual(payload["due_after_deposit_label"], "$85")
