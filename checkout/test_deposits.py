"""Held deposits: the record, the ledger, and spending it once.

A deposit is money taken before the visit. These tests pin the
mechanics every surface relies on: availability is computed from
the application ledger (settled + reserved), applications spend
oldest-first up to a limit, a reservation blocks a second sale
from promising the same money, settlement writes the deposit
into the sale's payment story as its own tender, and the tender
totals keep that money visibly separate from the day's takings.
"""
import datetime
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from bookings.models import Appointment
from checkout.cashup import compute_tender_totals
from checkout.deposits import (
    apply_deposits,
    available_by_appointment,
    deposit_amounts_for_sale,
    held_deposits,
    held_total,
    reserve_deposits,
    settle_deposit_applications,
)
from checkout.models import Deposit, DepositApplication, Payment, Sale
from checkout.sales import add_service_item, create_sale
from checkout.tender_totals import tender_totals
from clients.models import Client
from saloncore.models import Salon
from team.models import StaffMember


class DepositTestBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Dana"
        )
        self.client = Client.objects.create(
            salon=self.salon, first_name="Robin", last_name="Guest"
        )
        start = timezone.make_aware(datetime.datetime(2026, 12, 2, 17, 0))
        self.appointment = Appointment.objects.create(
            client=self.client,
            staff_member=self.staff,
            start=start,
            end=start + datetime.timedelta(hours=1),
            status="confirmed",
        )

    def make_deposit(self, amount="30.00", appointment=None, ref="txn-1",
                     purchased=datetime.date(2026, 11, 17)):
        return Deposit.objects.create(
            salon=self.salon,
            client=self.client,
            appointment=appointment or self.appointment,
            amount=Decimal(amount),
            external_reference=ref,
            description="Online Booking Deposit",
            purchased_at=timezone.make_aware(
                datetime.datetime.combine(purchased, datetime.time.min)
            ),
        )

    def make_sale(self, amount="85.00"):
        sale = create_sale(self.salon, client=self.client)
        add_service_item(sale, Decimal(amount), description="Women's Haircut")
        return sale


class HeldDepositTests(DepositTestBase):
    def test_held_total_sums_available_across_the_visit(self):
        other_start = timezone.make_aware(
            datetime.datetime(2026, 12, 2, 18, 30)
        )
        second = Appointment.objects.create(
            client=self.client,
            staff_member=self.staff,
            start=other_start,
            end=other_start + datetime.timedelta(minutes=45),
            status="confirmed",
        )
        self.make_deposit("30.00", ref="txn-1")
        self.make_deposit("22.73", appointment=second, ref="txn-2")
        visit = [self.appointment, second]
        self.assertEqual(held_total(visit), Decimal("52.73"))
        self.assertEqual(
            [d.external_reference for d in held_deposits(visit)],
            ["txn-1", "txn-2"],
        )
        by_appt = available_by_appointment(visit)
        self.assertEqual(by_appt[self.appointment.pk], Decimal("30.00"))
        self.assertEqual(by_appt[second.pk], Decimal("22.73"))

    def test_deposit_for_another_appointment_is_not_held(self):
        other_start = timezone.make_aware(
            datetime.datetime(2026, 12, 9, 17, 0)
        )
        other = Appointment.objects.create(
            client=self.client,
            staff_member=self.staff,
            start=other_start,
            end=other_start + datetime.timedelta(hours=1),
            status="confirmed",
        )
        self.make_deposit("30.00", appointment=other)
        self.assertEqual(held_total([self.appointment]), Decimal("0.00"))
        self.assertEqual(held_deposits([self.appointment]), [])

    def test_day_book_deposits_batch_the_ledger_and_respect_sale_state(self):
        self.make_deposit("30.00", ref="txn-older")
        self.make_deposit("20.00", ref="txn-newer")
        visit = [self.appointment]
        settled_sale = self.make_sale()
        apply_deposits(settled_sale, visit, Decimal("10.00"))
        DepositApplication.objects.filter(sale=settled_sale).update(sale=None)
        reserve_deposits(self.make_sale(), visit, Decimal("5.00"))
        voided_sale = self.make_sale()
        reserve_deposits(voided_sale, visit, Decimal("7.00"))
        voided_sale.status = Sale.Status.VOIDED
        voided_sale.save(update_fields=["status"])

        with self.assertNumQueries(3):
            available = available_by_appointment(visit)
        self.assertEqual(available, {self.appointment.pk: Decimal("35.00")})


class ApplyDepositTests(DepositTestBase):
    def test_apply_settles_as_deposit_tender_and_spends_once(self):
        deposit = self.make_deposit("30.00")
        sale = self.make_sale("85.00")
        applied = apply_deposits(sale, [self.appointment], sale.total)
        self.assertEqual(applied, Decimal("30.00"))
        payment = sale.payments.get(method=Payment.Method.DEPOSIT)
        self.assertEqual(payment.amount, Decimal("30.00"))
        self.assertEqual(payment.status, Payment.Status.COMPLETED)
        self.assertEqual(payment.provider_reference, "deposit:txn-1")
        application = deposit.applications.get()
        self.assertEqual(application.status, DepositApplication.Status.COMPLETED)
        self.assertEqual(application.sale, sale)
        self.assertEqual(application.payment, payment)
        deposit.refresh_from_db()
        self.assertEqual(deposit.status, Deposit.Status.APPLIED)
        self.assertEqual(deposit.available_amount(), Decimal("0.00"))
        # A second sale for the same visit finds nothing to spend.
        second = self.make_sale("85.00")
        self.assertEqual(
            apply_deposits(second, [self.appointment], second.total),
            Decimal("0.00"),
        )
        self.assertEqual(second.payments.count(), 0)
        self.assertEqual(deposit.applications.count(), 1)

    def test_apply_spends_oldest_first_and_caps_at_the_limit(self):
        older = self.make_deposit(
            "30.00", ref="txn-old", purchased=datetime.date(2026, 10, 21)
        )
        newer = self.make_deposit(
            "40.00", ref="txn-new", purchased=datetime.date(2026, 11, 17)
        )
        sale = self.make_sale("50.00")
        applied = apply_deposits(sale, [self.appointment], Decimal("50.00"))
        self.assertEqual(applied, Decimal("50.00"))
        older.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual(older.status, Deposit.Status.APPLIED)
        self.assertEqual(older.settled_amount(), Decimal("30.00"))
        self.assertEqual(newer.status, Deposit.Status.HELD)
        self.assertEqual(newer.settled_amount(), Decimal("20.00"))
        self.assertEqual(newer.available_amount(), Decimal("20.00"))
        amounts = {
            p.provider_reference: p.amount
            for p in sale.payments.filter(method=Payment.Method.DEPOSIT)
        }
        self.assertEqual(
            amounts,
            {"deposit:txn-old": Decimal("30.00"),
             "deposit:txn-new": Decimal("20.00")},
        )

    def test_apply_never_exceeds_the_deposit(self):
        self.make_deposit("30.00")
        sale = self.make_sale("85.00")
        applied = apply_deposits(sale, [self.appointment], Decimal("85.00"))
        self.assertEqual(applied, Decimal("30.00"))


class ReserveDepositTests(DepositTestBase):
    def test_reservation_blocks_a_second_sale_until_it_settles(self):
        deposit = self.make_deposit("30.00")
        ticket = self.make_sale("85.00")
        reserved = reserve_deposits(ticket, [self.appointment], Decimal("30.00"))
        self.assertEqual(reserved, Decimal("30.00"))
        # Reserved is not yet applied: no payment, deposit still held,
        # but nothing is available for anyone else.
        self.assertEqual(ticket.payments.count(), 0)
        deposit.refresh_from_db()
        self.assertEqual(deposit.status, Deposit.Status.HELD)
        self.assertEqual(deposit.settled_amount(), Decimal("0.00"))
        self.assertEqual(deposit.reserved_amount(), Decimal("30.00"))
        self.assertEqual(deposit.available_amount(), Decimal("0.00"))
        self.assertEqual(held_total([self.appointment]), Decimal("0.00"))
        self.assertEqual(
            deposit_amounts_for_sale(ticket),
            (Decimal("0.00"), Decimal("30.00")),
        )
        # Settlement completes the applications with their payments.
        settled = settle_deposit_applications(ticket)
        self.assertEqual(settled, Decimal("30.00"))
        payment = ticket.payments.get(method=Payment.Method.DEPOSIT)
        self.assertEqual(payment.status, Payment.Status.COMPLETED)
        deposit.refresh_from_db()
        self.assertEqual(deposit.status, Deposit.Status.APPLIED)
        # Settling again is a no-op: the money was spent exactly once.
        self.assertEqual(settle_deposit_applications(ticket), Decimal("0.00"))
        self.assertEqual(
            ticket.payments.filter(method=Payment.Method.DEPOSIT).count(), 1
        )

    def test_voided_sale_releases_its_reservation(self):
        deposit = self.make_deposit("30.00")
        ticket = self.make_sale("85.00")
        reserve_deposits(ticket, [self.appointment], Decimal("30.00"))
        ticket.status = Sale.Status.VOIDED
        ticket.save(update_fields=["status"])
        deposit.refresh_from_db()
        self.assertEqual(deposit.reserved_amount(), Decimal("0.00"))
        self.assertEqual(deposit.available_amount(), Decimal("30.00"))
        self.assertEqual(held_total([self.appointment]), Decimal("30.00"))

    def test_reserve_on_a_settled_sale_is_refused(self):
        self.make_deposit("30.00")
        sale = self.make_sale("85.00")
        sale.status = Sale.Status.COMPLETED
        sale.save(update_fields=["status"])
        with self.assertRaises(ValueError):
            reserve_deposits(sale, [self.appointment], Decimal("30.00"))


class GoDaddyDepositSettleTests(DepositTestBase):
    """The deferred route: a ticket awaiting only the remainder
    settles its deposit reservations in the reconciler's pass."""

    def _charge(self, txn_id, amount, occurred_at):
        from checkout.godaddy import GoDaddyTransactionData

        return GoDaddyTransactionData(
            transaction_id=txn_id,
            type="AUTHORIZE",
            status="COMPLETED",
            amount=Decimal(amount),
            occurred_at=occurred_at,
            entry_method="CL_ICC",
        )

    def test_reconcile_settles_the_reserved_deposit_with_the_ticket(self):
        from checkout.godaddy import begin_godaddy_payment, reconcile_godaddy

        class FakeClient:
            def __init__(self, transactions):
                self._transactions = transactions

            def list_transactions(self):
                return list(self._transactions)

        deposit = self.make_deposit("30.00")
        sale = self.make_sale("85.00")
        reserve_deposits(sale, [self.appointment], Decimal("30.00"))
        pending = begin_godaddy_payment(sale, amount=Decimal("55.00"))
        self.assertEqual(pending.amount, Decimal("55.00"))
        report = reconcile_godaddy(
            self.salon,
            client=FakeClient(
                [self._charge("gd-1", "55.00", timezone.now())]
            ),
            window=datetime.timedelta(minutes=30),
        )
        self.assertEqual(len(report.matched), 1)
        sale.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.COMPLETED)
        by_method = {
            p.method: p.amount for p in sale.payments.all()
        }
        self.assertEqual(
            by_method,
            {Payment.Method.GODADDY: Decimal("55.00"),
             Payment.Method.DEPOSIT: Decimal("30.00")},
        )
        deposit.refresh_from_db()
        self.assertEqual(deposit.status, Deposit.Status.APPLIED)
        tender = {(t["method"], t["amount"]) for t in sale.receipt.tender}
        self.assertEqual(
            tender, {("godaddy", "55.00"), ("deposit", "30.00")}
        )

    def test_begin_godaddy_payment_amount_guards(self):
        from checkout.godaddy import begin_godaddy_payment

        sale = self.make_sale("85.00")
        with self.assertRaises(ValueError):
            begin_godaddy_payment(sale, amount=Decimal("0"))
        with self.assertRaises(ValueError):
            begin_godaddy_payment(sale, amount=Decimal("90.00"))
        payment = begin_godaddy_payment(sale, amount=Decimal("85.00"))
        self.assertEqual(payment.amount, Decimal("85.00"))


class DepositTenderTruthTests(DepositTestBase):
    def test_tender_totals_show_deposit_as_its_own_line(self):
        """The deposit money was taken on its purchase day, in the
        previous system — at checkout it must surface as its own
        tender line on the settled sale, never folded into the
        day's cash, so the day reconciles without pretending the
        till took money it never saw."""
        self.make_deposit("30.00")
        sale = self.make_sale("85.00")
        apply_deposits(sale, [self.appointment], sale.total)
        Payment.objects.create(
            sale=sale,
            method=Payment.Method.CASH,
            amount=Decimal("55.00"),
            status=Payment.Status.COMPLETED,
            provider_reference="sale-cash",
        )
        sale.status = Sale.Status.COMPLETED
        sale.completed_at = timezone.now()
        sale.save(update_fields=["status", "completed_at"])
        now = timezone.now()
        totals = compute_tender_totals(
            self.salon,
            now - datetime.timedelta(days=1),
            now + datetime.timedelta(days=1),
        )
        self.assertEqual(totals["deposit"], Decimal("30.00"))
        self.assertEqual(totals["cash"], Decimal("55.00"))
        by_method = tender_totals(
            now - datetime.timedelta(days=1),
            now + datetime.timedelta(days=1),
            salon=self.salon,
        ).by_method
        self.assertEqual(by_method["deposit"], Decimal("30.00"))
        self.assertEqual(by_method["cash"], Decimal("55.00"))
        # The settled sale's payments reconcile to its total.
        self.assertEqual(
            sum(p.amount for p in sale.payments.all()), sale.total
        )
