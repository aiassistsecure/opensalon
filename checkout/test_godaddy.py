"""GoDaddy Tap to Pay: awaiting tickets and the reconciler.

The flow under test is the two-phase tender: ``begin_godaddy_payment``
parks a ticket in the awaiting state with its exact total and
timestamp; ``reconcile_godaddy`` matches completed charges from the
Transactions API to awaiting tickets (exact amount, inside the
window, oldest first, one charge settles one ticket) and settles
them with the real transaction id. Charges no ticket claims land
on the ledger and surface in the cashup unallocated report.
"""
import datetime
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from bookings.models import Appointment
from catalog.models import Product, StockMovement
from checkout.cashup import compute_tender_totals
from checkout.godaddy import (
    GoDaddyNotConfigured,
    GoDaddyTransactionData,
    begin_godaddy_payment,
    parse_transaction,
    reconcile_godaddy,
    unallocated_transactions,
)
from checkout.models import GoDaddyTransaction, Payment, Sale, SaleItem
from checkout.payments import GoDaddyProvider
from checkout.sales import add_product_item, add_service_item, create_sale
from clients.models import Client
from saloncore.models import Salon
from team.models import StaffMember

T0 = datetime.datetime(2026, 11, 30, 16, 0, tzinfo=datetime.timezone.utc)
WINDOW = datetime.timedelta(minutes=30)


class FakeGoDaddyClient:
    """Stands in for the Transactions API with a fixed feed."""

    def __init__(self, transactions):
        self._transactions = transactions

    def list_transactions(self):
        return list(self._transactions)


def charge(txn_id, amount, occurred_at, type="AUTHORIZE",
           status="COMPLETED", entry_method="CL_ICC"):
    return GoDaddyTransactionData(
        transaction_id=txn_id,
        type=type,
        status=status,
        amount=Decimal(amount),
        occurred_at=occurred_at,
        entry_method=entry_method,
    )


class GoDaddyTestBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint", timezone="UTC")

    def make_ticket(self, amount="85.00", pending_at=T0):
        sale = create_sale(self.salon)
        add_service_item(sale, Decimal(amount), description="Women's Haircut")
        payment = begin_godaddy_payment(sale)
        Payment.objects.filter(pk=payment.pk).update(created_at=pending_at)
        payment.refresh_from_db()
        return sale, payment

    def reconcile(self, transactions):
        return reconcile_godaddy(
            self.salon,
            client=FakeGoDaddyClient(transactions),
            window=WINDOW,
        )


class BeginGoDaddyPaymentTests(GoDaddyTestBase):
    def test_button_puts_ticket_into_awaiting_state(self):
        sale, payment = self.make_ticket()
        self.assertEqual(payment.method, Payment.Method.GODADDY)
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.assertEqual(payment.amount, Decimal("85.00"))
        self.assertEqual(payment.created_at, T0)
        sale.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.OPEN)
        self.assertIsNone(sale.completed_at)

    def test_awaiting_twice_is_refused(self):
        sale, _payment = self.make_ticket()
        with self.assertRaises(ValueError):
            begin_godaddy_payment(sale)

    def test_provider_charge_is_pending_never_completed(self):
        result = GoDaddyProvider().charge(Decimal("12.00"), reference="sale-1")
        self.assertTrue(result.success)
        self.assertEqual(result.status, "pending")
        refund = GoDaddyProvider().refund(
            Payment(provider_reference="txn-9"), Decimal("12.00"))
        self.assertEqual(refund.status, "refunded")
        self.assertEqual(refund.reference, "txn-9")


class ReconcileMatchTests(GoDaddyTestBase):
    def test_settlement_completes_only_eligible_linked_appointments(self):
        client = Client.objects.create(salon=self.salon, first_name="Guest")
        stylist = StaffMember.objects.create(salon=self.salon, display_name="Booked Stylist")
        substitute = StaffMember.objects.create(salon=self.salon, display_name="Performer")
        other_salon = Salon.objects.create(name="Other Salon", timezone="UTC")
        other_stylist = StaffMember.objects.create(salon=other_salon, display_name="Other Stylist")

        def appointment(status=Appointment.Status.BOOKED, staff=stylist):
            return Appointment.objects.create(
                client=client, staff_member=staff, service_name="Haircut",
                start=T0, end=T0 + datetime.timedelta(minutes=45), status=status,
            )

        booked = appointment()
        confirmed = appointment(Appointment.Status.CONFIRMED)
        cancelled = appointment(Appointment.Status.CANCELLED)
        unrelated = appointment()
        different_salon = appointment(staff=other_stylist)
        sale = create_sale(self.salon, client)
        for linked in (booked, confirmed, cancelled, different_salon):
            SaleItem.objects.create(
                sale=sale, kind=SaleItem.Kind.SERVICE, description="Haircut",
                unit_price=Decimal("25"), appointment=linked, performed_by=substitute,
            )
        pending = begin_godaddy_payment(sale)
        Payment.objects.filter(pk=pending.pk).update(created_at=T0)
        booked.refresh_from_db()
        self.assertEqual(booked.status, Appointment.Status.BOOKED)

        report = self.reconcile([
            charge("exact-lines", "100.00", T0 + datetime.timedelta(minutes=5)),
        ])

        self.assertEqual(len(report.matched), 1)
        sale.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.COMPLETED)
        for linked in (booked, confirmed):
            linked.refresh_from_db()
            self.assertEqual(linked.status, Appointment.Status.COMPLETED)
            self.assertEqual(linked.updated_at, sale.completed_at)
            self.assertEqual(linked.staff_member_id, stylist.pk)
        cancelled.refresh_from_db()
        self.assertEqual(cancelled.status, Appointment.Status.CANCELLED)
        for unaffected in (unrelated, different_salon):
            unaffected.refresh_from_db()
            self.assertEqual(unaffected.status, Appointment.Status.BOOKED)
        self.assertEqual(
            set(sale.items.values_list("performed_by_id", flat=True)), {substitute.pk},
        )

    def test_exact_amount_in_window_settles_the_ticket(self):
        product = Product.objects.create(
            salon=self.salon, name="Shampoo", price=Decimal("30.00"))
        StockMovement.objects.create(
            product=product, kind=StockMovement.Kind.RECEIVE,
            quantity_delta=3, note="opening")
        sale = create_sale(self.salon)
        add_service_item(sale, Decimal("85.00"), description="Cut")
        add_product_item(sale, product)
        payment = begin_godaddy_payment(sale)
        Payment.objects.filter(pk=payment.pk).update(created_at=T0)

        report = self.reconcile([
            charge("txn-1", "115.00", T0 + datetime.timedelta(minutes=5)),
        ])

        self.assertEqual(len(report.matched), 1)
        self.assertEqual(report.unallocated, [])
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.COMPLETED)
        self.assertEqual(payment.provider_reference, "txn-1")
        sale.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.COMPLETED)
        self.assertIsNotNone(sale.completed_at)
        self.assertEqual(sale.receipt.total, Decimal("115.00"))
        movement = StockMovement.objects.get(
            product=product, kind=StockMovement.Kind.SALE)
        self.assertEqual(movement.quantity_delta, -1)
        ledger = GoDaddyTransaction.objects.get(transaction_id="txn-1")
        self.assertEqual(ledger.payment, payment)
        self.assertEqual(ledger.entry_method, "CL_ICC")
        # The settled tender counts in the cashup totals.
        totals = compute_tender_totals(
            self.salon,
            T0 - datetime.timedelta(days=1),
            T0 + datetime.timedelta(days=1),
        )
        self.assertEqual(totals, {"godaddy": Decimal("115.00")})

    def test_wrong_amount_does_not_settle(self):
        sale, payment = self.make_ticket()
        report = self.reconcile([
            charge("txn-x", "999.00", T0 + datetime.timedelta(minutes=5)),
        ])
        self.assertEqual(report.matched, [])
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.PENDING)
        sale.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.OPEN)

    def test_charge_outside_window_does_not_settle(self):
        _sale, payment = self.make_ticket()
        report = self.reconcile([
            charge("txn-late", "85.00", T0 + datetime.timedelta(minutes=31)),
        ])
        self.assertEqual(report.matched, [])
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.PENDING)

    def test_charge_before_the_ticket_awaited_does_not_settle(self):
        _sale, payment = self.make_ticket()
        report = self.reconcile([
            charge("txn-early", "85.00", T0 - datetime.timedelta(minutes=1)),
        ])
        self.assertEqual(report.matched, [])
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.PENDING)

    def test_capture_echo_and_failed_charges_never_settle(self):
        _sale, payment = self.make_ticket()
        report = self.reconcile([
            charge("txn-cap", "85.00", T0 + datetime.timedelta(minutes=5),
                   type="CAPTURE"),
            charge("txn-fail", "85.00", T0 + datetime.timedelta(minutes=6),
                   status="FAILED"),
        ])
        self.assertEqual(report.matched, [])
        self.assertEqual(report.unallocated, [])
        self.assertEqual(GoDaddyTransaction.objects.count(), 0)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.PENDING)

    def test_a_second_pass_never_rematches_a_settled_charge(self):
        _sale, payment = self.make_ticket()
        feed = [charge("txn-1", "85.00", T0 + datetime.timedelta(minutes=5))]
        self.reconcile(feed)
        report = self.reconcile(feed)
        self.assertEqual(report.matched, [])
        self.assertEqual(report.unallocated, [])
        self.assertEqual(GoDaddyTransaction.objects.count(), 1)


class ReconcileStealingTests(GoDaddyTestBase):
    def test_two_amounts_a_charge_settles_only_its_own_ticket(self):
        _sale_a, payment_a = self.make_ticket("50.00")
        _sale_b, payment_b = self.make_ticket("75.00")
        report = self.reconcile([
            charge("txn-75", "75.00", T0 + datetime.timedelta(minutes=4)),
        ])
        self.assertEqual(len(report.matched), 1)
        payment_a.refresh_from_db()
        payment_b.refresh_from_db()
        self.assertEqual(payment_a.status, Payment.Status.PENDING)
        self.assertEqual(payment_b.status, Payment.Status.COMPLETED)
        self.assertEqual(payment_b.provider_reference, "txn-75")

    def test_same_amount_twice_oldest_ticket_settles_first(self):
        _sale_a, older = self.make_ticket("60.00", pending_at=T0)
        _sale_b, newer = self.make_ticket(
            "60.00", pending_at=T0 + datetime.timedelta(minutes=2))
        report = self.reconcile([
            charge("txn-only", "60.00", T0 + datetime.timedelta(minutes=5)),
        ])
        self.assertEqual(len(report.matched), 1)
        older.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual(older.status, Payment.Status.COMPLETED)
        self.assertEqual(older.provider_reference, "txn-only")
        self.assertEqual(newer.status, Payment.Status.PENDING)
        # The next charge of that amount settles the remaining ticket.
        report = self.reconcile([
            charge("txn-next", "60.00", T0 + datetime.timedelta(minutes=6)),
        ])
        self.assertEqual(len(report.matched), 1)
        newer.refresh_from_db()
        self.assertEqual(newer.status, Payment.Status.COMPLETED)
        self.assertEqual(newer.provider_reference, "txn-next")


class UnallocatedReportTests(GoDaddyTestBase):
    def test_unmatched_charge_lands_in_the_cashup_unallocated_report(self):
        self.make_ticket()
        self.reconcile([
            charge("txn-orphan", "42.50", T0 + datetime.timedelta(minutes=3)),
        ])
        rows = unallocated_transactions(
            self.salon,
            T0 - datetime.timedelta(hours=1),
            T0 + datetime.timedelta(hours=1),
        )
        self.assertEqual([row.transaction_id for row in rows], ["txn-orphan"])
        self.assertEqual(rows[0].amount, Decimal("42.50"))
        out = StringIO()
        call_command(
            "run_cashup",
            salon_id=self.salon.pk,
            since=(T0 - datetime.timedelta(hours=1)).isoformat(),
            until=(T0 + datetime.timedelta(hours=1)).isoformat(),
            stdout=out,
        )
        text = out.getvalue()
        self.assertIn("Unallocated GoDaddy transactions", text)
        self.assertIn("txn-orphan", text)
        self.assertIn("42.50", text)

    def test_matched_charge_is_not_unallocated(self):
        self.make_ticket()
        self.reconcile([
            charge("txn-1", "85.00", T0 + datetime.timedelta(minutes=5)),
        ])
        rows = unallocated_transactions(
            self.salon,
            T0 - datetime.timedelta(hours=1),
            T0 + datetime.timedelta(hours=1),
        )
        self.assertEqual(rows, [])


class ClientParsingTests(TestCase):
    def test_parse_transaction_reads_the_api_shape(self):
        parsed = parse_transaction({
            "transactionId": "77ba99f0-cf94-4e32-8061-c29c922eaef9",
            "type": "AUTHORIZE",
            "status": "COMPLETED",
            "amount": {"amountType": "DETAILED", "total": 108,
                       "currency": "USD"},
            "createdAt": "2026-11-28T19:16:02Z",
            "fundingSource": {
                "sourceType": "PAYMENT_CARD",
                "cardDetail": {
                    "type": "VISA",
                    "entryDetails": {"entryMethod": "CL_ICC",
                                     "customerPresent": True},
                },
            },
        })
        self.assertEqual(parsed.amount, Decimal("1.08"))
        self.assertEqual(parsed.entry_method, "CL_ICC")
        self.assertEqual(
            parsed.occurred_at,
            datetime.datetime(2026, 11, 28, 19, 16, 2,
                              tzinfo=datetime.timezone.utc),
        )

    def test_parse_transaction_skips_items_it_cannot_report(self):
        self.assertIsNone(parse_transaction({"type": "AUTHORIZE"}))
        self.assertIsNone(parse_transaction(
            {"transactionId": "x", "amount": {}}))


class ConfigurationTests(GoDaddyTestBase):
    @override_settings(OPENSALON_GODADDY_API_TOKEN="",
                       OPENSALON_GODADDY_STORE_ID="")
    def test_reconcile_without_credentials_is_a_clean_error(self):
        with self.assertRaises(GoDaddyNotConfigured):
            reconcile_godaddy(self.salon)

    @override_settings(OPENSALON_GODADDY_API_TOKEN="",
                       OPENSALON_GODADDY_STORE_ID="")
    def test_reconcile_command_without_credentials_is_a_clean_error(self):
        with self.assertRaises(CommandError):
            call_command(
                "reconcile_godaddy", salon_id=self.salon.pk,
                stdout=StringIO())
