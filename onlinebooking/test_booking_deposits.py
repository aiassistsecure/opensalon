"""DEP-2: the deposit obligation an online booking records.

The salon's DepositPolicy is the arithmetic; an online booking
records what it owes on the appointment itself (amount + due
state) — the obligation only, never money taken. These pins
cover the policy kinds against the price book's own resolution
(stylist's level row, Base fallback), and the silence when
there is nothing to owe.
"""
import datetime
from decimal import Decimal

from django.test import TestCase

from bookings.models import Appointment
from checkout.models import DepositPolicy
from clients.models import Client
from onlinebooking.services import (
    create_online_booking,
    deposit_due_for,
    deposit_dues,
)
from saloncore.models import (
    Salon,
    Service,
    ServiceCategory,
    ServicePrice,
    StaffLevel,
)
from team.models import RosterPattern, StaffMember

MONDAY = datetime.date(2026, 11, 2)  # a Monday
UTC = datetime.timezone.utc


def at(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=UTC)


class OnlineBookingDepositBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Deposit Salon", timezone="UTC")
        self.level = StaffLevel.objects.create(
            salon=self.salon, name="Level 6"
        )
        self.base = StaffLevel.objects.create(salon=self.salon, name="Base")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Online Stylist",
            online_bookable=True, staff_level=self.level,
        )
        self.client = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Example"
        )
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=category, name="Haircut", service_minutes=45
        )
        ServicePrice.objects.create(
            service=self.service, staff_level=self.level,
            amount=Decimal("80.00"),
        )
        RosterPattern.objects.create(
            staff_member=self.staff, weekday=0,
            start_time=datetime.time(9, 0), end_time=datetime.time(17, 0),
        )

    def policy(self, kind, value="0"):
        return DepositPolicy.objects.create(
            salon=self.salon, kind=kind, value=Decimal(value)
        )

    def book(self, hour=10):
        return create_online_booking(
            client=self.client, staff_member=self.staff,
            service=self.service, start=at(MONDAY, hour),
        )


class DepositRecordingTests(OnlineBookingDepositBase):
    def test_percent_policy_records_the_due_amount_and_state(self):
        self.policy(DepositPolicy.Kind.PERCENT, "25")
        appt = self.book()
        self.assertEqual(appt.deposit_due_amount, Decimal("20.00"))
        self.assertEqual(appt.deposit_state, Appointment.DepositState.DUE)

    def test_flat_policy_records_the_flat_amount(self):
        self.policy(DepositPolicy.Kind.FLAT, "30")
        appt = self.book()
        self.assertEqual(appt.deposit_due_amount, Decimal("30.00"))
        self.assertEqual(appt.deposit_state, Appointment.DepositState.DUE)

    def test_full_prepay_records_the_whole_total(self):
        self.policy(DepositPolicy.Kind.FULL_PREPAY)
        appt = self.book()
        self.assertEqual(appt.deposit_due_amount, Decimal("80.00"))

    def test_no_policy_records_the_default_25_percent(self):
        # Mark's default (2026-11-30): a salon that has never
        # configured a policy takes 25% — the booking records
        # it like any configured percent policy.
        appt = self.book()
        self.assertEqual(appt.deposit_due_amount, Decimal("20.00"))
        self.assertEqual(appt.deposit_state, Appointment.DepositState.DUE)

    def test_none_policy_records_nothing(self):
        self.policy(DepositPolicy.Kind.NONE, "25")
        appt = self.book()
        self.assertEqual(appt.deposit_due_amount, Decimal("0.00"))
        self.assertEqual(appt.deposit_state, Appointment.DepositState.NONE)

    def test_recording_creates_no_money_taken_record(self):
        # The obligation lives on the appointment; checkout's
        # Deposit (money actually held) stays untouched.
        from checkout.models import Deposit

        self.policy(DepositPolicy.Kind.PERCENT, "25")
        self.book()
        self.assertEqual(Deposit.objects.count(), 0)


class DepositMathTests(OnlineBookingDepositBase):
    def test_default_policy_is_percent_at_25(self):
        policy = DepositPolicy.for_salon(self.salon)
        self.assertIsNone(policy.pk)
        self.assertEqual(policy.kind, DepositPolicy.Kind.PERCENT)
        self.assertEqual(policy.value, Decimal("25"))
        due = deposit_due_for(self.salon, self.service, self.staff)
        self.assertEqual(due, Decimal("20.00"))

    def test_due_matches_the_policys_own_math(self):
        policy = self.policy(DepositPolicy.Kind.PERCENT, "33")
        due = deposit_due_for(self.salon, self.service, self.staff)
        self.assertEqual(due, policy.deposit_due(Decimal("80.00")))
        self.assertEqual(due, Decimal("26.40"))

    def test_flat_due_never_exceeds_the_total(self):
        policy = self.policy(DepositPolicy.Kind.FLAT, "200")
        due = deposit_due_for(self.salon, self.service, self.staff)
        self.assertEqual(due, policy.deposit_due(Decimal("80.00")))
        self.assertEqual(due, Decimal("80.00"))

    def test_base_level_price_is_the_fallback_total(self):
        # A stylist with no level of their own prices at the
        # Base (menu) row — the day book's resolution.
        unlevelled = StaffMember.objects.create(
            salon=self.salon, display_name="Menu Stylist",
            online_bookable=True,
        )
        ServicePrice.objects.create(
            service=self.service, staff_level=self.base,
            amount=Decimal("60.00"),
        )
        self.policy(DepositPolicy.Kind.PERCENT, "50")
        due = deposit_due_for(self.salon, self.service, unlevelled)
        self.assertEqual(due, Decimal("30.00"))

    def test_unpriced_service_owes_nothing(self):
        category = self.service.category
        unpriced = Service.objects.create(
            category=category, name="Mystery", service_minutes=30
        )
        self.policy(DepositPolicy.Kind.PERCENT, "25")
        due = deposit_due_for(self.salon, unpriced, self.staff)
        self.assertEqual(due, Decimal("0.00"))
        self.assertEqual(
            deposit_dues(self.salon, [unpriced], [self.staff]), {}
        )

    def test_dues_map_omits_zero_pairs(self):
        self.policy(DepositPolicy.Kind.PERCENT, "25")
        dues = deposit_dues(self.salon, [self.service], [self.staff])
        self.assertEqual(
            dues, {(self.service.pk, self.staff.pk): Decimal("20.00")}
        )
