"""Provider-agnostic tender auto-match (Money Autopilot II).

The pattern generalised from the deferred-tender reconciler: exact amount
+ tender, external record inside the window after the payment was
recorded, oldest first, one record to one payment, the match
stamps the payment's provider_reference. Proposals are read-only;
both unmatched sides surface for the cashup report.
"""
import datetime
from decimal import Decimal

from django.test import TestCase

from checkout.models import Payment
from checkout.sales import add_service_item, create_sale
from checkout.tender_match import (
    ExternalTenderRecord,
    apply_tender_matches,
    propose_tender_matches,
    unmatched_for_cashup,
)
from saloncore.models import Salon

T0 = datetime.datetime(2026, 11, 30, 16, 0, tzinfo=datetime.timezone.utc)
WINDOW = datetime.timedelta(minutes=30)


def record(reference, tender, amount, occurred_at):
    return ExternalTenderRecord(
        reference=reference, tender=tender,
        amount=Decimal(amount), occurred_at=occurred_at,
    )


class TenderMatchBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint", timezone="UTC")

    def make_payment(self, amount="85.00", method=Payment.Method.EXTERNAL,
                     status=Payment.Status.COMPLETED, reference="",
                     recorded_at=T0):
        sale = create_sale(self.salon)
        add_service_item(sale, Decimal(amount), description="Cut")
        payment = Payment.objects.create(
            sale=sale, method=method, amount=Decimal(amount),
            status=status, provider_reference=reference,
        )
        Payment.objects.filter(pk=payment.pk).update(created_at=recorded_at)
        payment.refresh_from_db()
        return payment

    def propose(self, records, **kwargs):
        kwargs.setdefault("window", WINDOW)
        return propose_tender_matches(self.salon, records, **kwargs)


class ProposeMatchTests(TenderMatchBase):
    def test_exact_amount_tender_and_window_matches(self):
        payment = self.make_payment()
        report = self.propose([
            record("ext-1", "external", "85.00",
                   T0 + datetime.timedelta(minutes=5)),
        ])
        self.assertEqual(report.matched, [(payment, report.matched[0][1])])
        self.assertEqual(report.unmatched_payments, [])
        self.assertEqual(report.unmatched_records, [])

    def test_proposal_is_read_only(self):
        payment = self.make_payment()
        self.propose([
            record("ext-1", "external", "85.00",
                   T0 + datetime.timedelta(minutes=5)),
        ])
        payment.refresh_from_db()
        self.assertEqual(payment.provider_reference, "")

    def test_wrong_tender_or_amount_does_not_match(self):
        self.make_payment()
        report = self.propose([
            record("ext-cash", "cash", "85.00",
                   T0 + datetime.timedelta(minutes=5)),
            record("ext-amt", "external", "84.00",
                   T0 + datetime.timedelta(minutes=5)),
        ])
        self.assertEqual(report.matched, [])
        self.assertEqual(len(report.unmatched_records), 2)
        self.assertEqual(len(report.unmatched_payments), 1)

    def test_outside_window_or_before_payment_does_not_match(self):
        self.make_payment()
        report = self.propose([
            record("ext-late", "external", "85.00",
                   T0 + datetime.timedelta(minutes=31)),
            record("ext-early", "external", "85.00",
                   T0 - datetime.timedelta(minutes=1)),
        ])
        self.assertEqual(report.matched, [])
        self.assertEqual(len(report.unmatched_records), 2)

    def test_same_amount_oldest_payment_matches_first(self):
        older = self.make_payment(recorded_at=T0)
        newer = self.make_payment(
            recorded_at=T0 + datetime.timedelta(minutes=2))
        report = self.propose([
            record("ext-1", "external", "85.00",
                   T0 + datetime.timedelta(minutes=5)),
        ])
        self.assertEqual([p.pk for p, _r in report.matched], [older.pk])
        self.assertEqual(report.unmatched_payments, [newer])

    def test_a_reference_matches_at_most_one_payment(self):
        self.make_payment()
        self.make_payment()
        report = self.propose([
            record("ext-1", "external", "85.00",
                   T0 + datetime.timedelta(minutes=5)),
            record("ext-1", "external", "85.00",
                   T0 + datetime.timedelta(minutes=6)),
        ])
        self.assertEqual(len(report.matched), 1)
        self.assertEqual(len(report.unmatched_records), 1)
        self.assertEqual(len(report.unmatched_payments), 1)

    def test_stamped_refunded_and_failed_payments_are_not_candidates(self):
        self.make_payment(reference="already-known")
        self.make_payment(status=Payment.Status.REFUNDED)
        self.make_payment(status=Payment.Status.FAILED)
        report = self.propose([
            record("ext-1", "external", "85.00",
                   T0 + datetime.timedelta(minutes=5)),
        ])
        self.assertEqual(report.matched, [])
        self.assertEqual(report.unmatched_payments, [])

    def test_pending_payment_is_a_candidate(self):
        payment = self.make_payment(status=Payment.Status.PENDING)
        report = self.propose([
            record("ext-1", "external", "85.00",
                   T0 + datetime.timedelta(minutes=5)),
        ])
        self.assertEqual([p.pk for p, _r in report.matched], [payment.pk])

    def test_period_scope_excludes_payments_outside_it(self):
        self.make_payment(recorded_at=T0 - datetime.timedelta(days=2))
        inside = self.make_payment()
        report = self.propose(
            [record("ext-1", "external", "85.00",
                    T0 + datetime.timedelta(minutes=5))],
            since=T0 - datetime.timedelta(hours=1),
            until=T0 + datetime.timedelta(hours=1),
        )
        self.assertEqual([p.pk for p, _r in report.matched], [inside.pk])
        self.assertEqual(report.unmatched_payments, [])

    def test_invalid_records_are_refused(self):
        with self.assertRaises(ValueError):
            self.propose([record("", "external", "85.00", T0)])
        with self.assertRaises(ValueError):
            self.propose([record("ext-1", "not-a-tender", "85.00", T0)])
        with self.assertRaises(ValueError):
            self.propose([record("ext-1", "external", "0.00", T0)])


class ApplyMatchTests(TenderMatchBase):
    def test_apply_stamps_the_external_reference_only(self):
        payment = self.make_payment()
        report = apply_tender_matches(
            self.salon,
            [record("ext-9", "external", "85.00",
                    T0 + datetime.timedelta(minutes=5))],
            window=WINDOW,
        )
        self.assertEqual(len(report.matched), 1)
        payment.refresh_from_db()
        self.assertEqual(payment.provider_reference, "ext-9")
        self.assertEqual(payment.status, Payment.Status.COMPLETED)

    def test_apply_is_idempotent_once_stamped(self):
        self.make_payment()
        feed = [record("ext-9", "external", "85.00",
                       T0 + datetime.timedelta(minutes=5))]
        apply_tender_matches(self.salon, feed, window=WINDOW)
        report = apply_tender_matches(self.salon, feed, window=WINDOW)
        self.assertEqual(report.matched, [])
        self.assertEqual(len(report.unmatched_records), 1)


class CashupUnmatchedTests(TenderMatchBase):
    def test_unmatched_sides_surface_for_the_cashup_report(self):
        self.make_payment(amount="85.00")
        self.make_payment(amount="40.00")
        report = unmatched_for_cashup(
            self.salon,
            [
                record("ext-1", "external", "85.00",
                       T0 + datetime.timedelta(minutes=5)),
                record("ext-orphan", "external", "12.50",
                       T0 + datetime.timedelta(minutes=6)),
            ],
            since=T0 - datetime.timedelta(hours=1),
            until=T0 + datetime.timedelta(hours=1),
            window=WINDOW,
        )
        self.assertEqual(len(report.matched), 1)
        self.assertEqual(
            [p.amount for p in report.unmatched_payments],
            [Decimal("40.00")],
        )
        self.assertEqual(
            [r.reference for r in report.unmatched_records], ["ext-orphan"])

    def test_cashup_report_needs_a_valid_period(self):
        with self.assertRaises(ValueError):
            unmatched_for_cashup(self.salon, [], None, T0)
        with self.assertRaises(ValueError):
            unmatched_for_cashup(
                self.salon, [], T0, T0 - datetime.timedelta(hours=1))
