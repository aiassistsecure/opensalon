"""MA-1 tests: no-show risk score + deposit suggestion (bookings)."""
import datetime
from decimal import Decimal

from django.test import TestCase

from bookings.models import Appointment
from bookings.noshow_risk import (
    NEUTRAL_SCORE, Band, HistoryCounts, HistoryEvent,
    band_for_score, client_no_show_risk, score_counts, score_events,
    suggest_deposit,
)
from checkout.models import DepositPolicy
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


class ScoreCountsTests(TestCase):
    def test_no_history_is_neutral(self):
        self.assertEqual(score_counts(HistoryCounts()), NEUTRAL_SCORE)
        self.assertEqual(band_for_score(NEUTRAL_SCORE), Band.STANDARD)

    def test_all_completed_is_low(self):
        score = score_counts(HistoryCounts(completed=10))
        self.assertAlmostEqual(score, 1 / 14)
        self.assertEqual(band_for_score(score), Band.LOW)

    def test_all_no_shows_is_high(self):
        score = score_counts(HistoryCounts(no_shows=10))
        self.assertAlmostEqual(score, 11 / 14)
        self.assertEqual(band_for_score(score), Band.HIGH)

    def test_all_late_cancels_is_elevated(self):
        score = score_counts(HistoryCounts(late_cancels=10))
        self.assertAlmostEqual(score, 0.5)
        self.assertEqual(band_for_score(score), Band.ELEVATED)

    def test_early_cancels_weigh_far_less_than_no_shows(self):
        early = score_counts(HistoryCounts(cancelled_in_window=10))
        self.assertAlmostEqual(early, 2.5 / 14)
        self.assertLess(early, score_counts(HistoryCounts(no_shows=10)))

    def test_mixed_history(self):
        score = score_counts(HistoryCounts(completed=5, no_shows=5))
        self.assertAlmostEqual(score, 6 / 14)

    def test_score_always_in_unit_interval(self):
        for counts in (HistoryCounts(no_shows=1000),
                       HistoryCounts(completed=1000),
                       HistoryCounts(late_cancels=3, completed=1)):
            self.assertTrue(0.0 <= score_counts(counts) <= 1.0)


class ScoreEventsTests(TestCase):
    def test_recent_no_show_scores_higher_than_old_one(self):
        base = [HistoryEvent("completed", NOW)] * 9
        recent = score_events(base + [HistoryEvent("no_show", NOW)], now=NOW)
        old = score_events(
            base + [HistoryEvent(
                "no_show", NOW - datetime.timedelta(days=720))], now=NOW)
        self.assertGreater(recent, old)
        self.assertAlmostEqual(recent, 2 / 14)

    def test_unknown_kind_raises(self):
        with self.assertRaises(ValueError):
            score_events([HistoryEvent("bogus", NOW)], now=NOW)


class SuggestDepositTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example", timezone="UTC")

    def _policy(self, kind, value="0"):
        return DepositPolicy.objects.create(
            salon=self.salon, kind=kind, value=Decimal(value))

    def test_low_band_suggests_no_deposit(self):
        s = suggest_deposit(0.10, self._policy(DepositPolicy.Kind.PERCENT, "25"))
        self.assertEqual((s.band, s.kind), (Band.LOW, DepositPolicy.Kind.NONE))

    def test_standard_band_suggests_salon_policy_unchanged(self):
        s = suggest_deposit(0.25, self._policy(DepositPolicy.Kind.PERCENT, "25"))
        self.assertEqual((s.kind, s.value), (DepositPolicy.Kind.PERCENT, Decimal("25")))

    def test_elevated_doubles_percent(self):
        s = suggest_deposit(0.50, self._policy(DepositPolicy.Kind.PERCENT, "25"))
        self.assertEqual((s.kind, s.value), (DepositPolicy.Kind.PERCENT, Decimal("50")))

    def test_elevated_doubles_flat_and_caps_percent(self):
        s = suggest_deposit(0.50, self._policy(DepositPolicy.Kind.FLAT, "30"))
        self.assertEqual(s.value, Decimal("60"))
        other = Salon.objects.create(name="Other", timezone="UTC")
        p = DepositPolicy.objects.create(
            salon=other, kind=DepositPolicy.Kind.PERCENT, value=Decimal("80"))
        self.assertEqual(suggest_deposit(0.50, p).value, 100)

    def test_elevated_with_none_policy_uses_default_doubled(self):
        s = suggest_deposit(0.50, self._policy(DepositPolicy.Kind.NONE))
        self.assertEqual((s.kind, s.value), (DepositPolicy.Kind.PERCENT, Decimal("50")))

    def test_high_band_suggests_full_prepay(self):
        s = suggest_deposit(0.90, self._policy(DepositPolicy.Kind.PERCENT, "25"))
        self.assertEqual(s.kind, DepositPolicy.Kind.FULL_PREPAY)

    def test_default_policy_is_dep2_default_percent_25(self):
        # No stored policy: for_salon default (percent 25) is the base.
        s = suggest_deposit(0.25, DepositPolicy.for_salon(self.salon))
        self.assertEqual((s.policy_kind, s.policy_value),
                         (DepositPolicy.Kind.PERCENT, Decimal("25")))

    def test_suggestion_never_saves_or_mutates_policy(self):
        policy = self._policy(DepositPolicy.Kind.PERCENT, "25")
        suggest_deposit(0.90, policy)
        policy.refresh_from_db()
        self.assertEqual((policy.kind, policy.value),
                         (DepositPolicy.Kind.PERCENT, Decimal("25")))
        self.assertEqual(DepositPolicy.objects.count(), 1)


class ClientRiskTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        self.client = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Example")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=cat, name="Haircut", service_minutes=45)

    def _appt(self, start, status, *, updated=None, client=None):
        a = Appointment.objects.create(
            client=client or self.client, staff_member=self.staff,
            service=self.service, start=start,
            end=start + datetime.timedelta(minutes=45), status=status)
        if updated is not None:
            Appointment.objects.filter(pk=a.pk).update(updated_at=updated)
            a.refresh_from_db()
        return a

    def test_client_with_no_history_is_neutral_standard(self):
        r = client_no_show_risk(self.client, now=NOW)
        self.assertEqual(r.score, NEUTRAL_SCORE)
        self.assertEqual(r.band, Band.STANDARD)
        self.assertEqual(r.suggestion.kind, DepositPolicy.Kind.PERCENT)
        self.assertEqual(r.suggestion.value, Decimal("25"))

    def test_counts_classification_incl_late_vs_early_cancel(self):
        day = NOW - datetime.timedelta(days=7)
        S = Appointment.Status
        self._appt(day, S.COMPLETED)
        self._appt(day, S.NO_SHOW)
        self._appt(day, S.CANCELLED, updated=day + datetime.timedelta(hours=1))
        self._appt(day, S.CANCELLED, updated=day - datetime.timedelta(hours=2))
        self._appt(day, S.BOOKED)  # not an outcome: ignored
        r = client_no_show_risk(self.client, now=NOW)
        self.assertEqual(
            (r.counts.completed, r.counts.no_shows,
             r.counts.late_cancels, r.counts.cancelled_in_window),
            (1, 1, 1, 1))
        self.assertTrue(0.0 <= r.score <= 1.0)

    def test_other_clients_history_never_leaks(self):
        other = Client.objects.create(
            salon=self.salon, first_name="Other", last_name="Guest")
        self._appt(NOW - datetime.timedelta(days=1),
                   Appointment.Status.NO_SHOW, client=other)
        r = client_no_show_risk(self.client, now=NOW)
        self.assertEqual(r.counts.total, 0)
        self.assertEqual(r.score, NEUTRAL_SCORE)

    def test_assessment_writes_nothing(self):
        self._appt(NOW - datetime.timedelta(days=1),
                   Appointment.Status.NO_SHOW)
        client_no_show_risk(self.client, now=NOW)
        self.assertEqual(DepositPolicy.objects.count(), 0)
        appt = Appointment.objects.get()
        self.assertEqual(appt.deposit_state, Appointment.DepositState.NONE)
        self.assertEqual(appt.deposit_due_amount, Decimal("0.00"))
