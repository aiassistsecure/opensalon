"""DEP-2 on the public booking page: the guest is told the
deposit before they confirm and again once booked, the
appointment carries the obligation, and the day book's pack
shows the desk what is due. No policy (or a zero due) stays
silent everywhere.
"""
import datetime
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from checkout.models import DepositPolicy
from saloncore.models import (
    Salon,
    Service,
    ServiceCategory,
    ServicePrice,
    StaffLevel,
)
from team.models import RosterPattern, StaffMember

SENTENCE = "A deposit of $20 is due to hold this booking."


class BookingDepositPageBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(
            name="Deposit Salon", timezone="UTC", currency="USD"
        )
        category = ServiceCategory.objects.create(
            salon=self.salon, name="Cuts"
        )
        self.service = Service.objects.create(
            category=category, name="Signature Cut", service_minutes=60
        )
        self.level = StaffLevel.objects.create(
            salon=self.salon, name="Level 6"
        )
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Dana Stylist",
            staff_level=self.level,
        )
        ServicePrice.objects.create(
            service=self.service, staff_level=self.level,
            amount=Decimal("80.00"),
        )
        self.tomorrow = timezone.now().date() + datetime.timedelta(days=1)
        RosterPattern.objects.create(
            staff_member=self.staff, weekday=self.tomorrow.weekday(),
            start_time=datetime.time(9, 0), end_time=datetime.time(12, 0),
        )

    def policy(self, kind, value="0"):
        return DepositPolicy.objects.create(
            salon=self.salon, kind=kind, value=Decimal(value)
        )

    def confirm(self, **over):
        payload = {
            "service": self.service.pk,
            "staff": self.staff.pk,
            "day": self.tomorrow.isoformat(),
            "time": "9:00",
            "first_name": "Pat",
            "last_name": "Guest",
            "phone": "5550100",
            "email": "pat@example.test",
            "format": "json",
        }
        payload.update(over)
        return self.client.post(reverse("webui:book_confirm"), payload)


class BookingDepositShownTests(BookingDepositPageBase):
    def setUp(self):
        super().setUp()
        self.policy(DepositPolicy.Kind.PERCENT, "25")

    def test_booking_page_payload_names_the_deposit(self):
        resp = self.client.get(reverse("webui:book"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "deposit_labels")
        self.assertContains(resp, "$20")

    def test_confirm_answers_with_the_deposit_label(self):
        body = self.confirm().json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["deposit_label"], "$20")

    def test_booking_records_the_obligation(self):
        self.confirm()
        appt = Appointment.objects.get(staff_member=self.staff)
        self.assertEqual(appt.deposit_due_amount, Decimal("20.00"))
        self.assertEqual(appt.deposit_state, Appointment.DepositState.DUE)

    def test_done_page_names_the_deposit(self):
        payload = {
            "service": self.service.pk,
            "staff": self.staff.pk,
            "day": self.tomorrow.isoformat(),
            "time": "9:00",
            "first_name": "Pat",
            "last_name": "Guest",
            "phone": "5550100",
            "email": "pat@example.test",
        }
        resp = self.client.post(reverse("webui:book_confirm"), payload)
        self.assertEqual(resp.status_code, 302)
        done = self.client.get(resp.url)
        self.assertContains(done, SENTENCE)

    def test_pack_entry_shows_the_desk_the_due_deposit(self):
        self.confirm()
        appt = Appointment.objects.get(staff_member=self.staff)
        pack = self.client.get(
            reverse("webui:daybook_pack"),
            {"date": self.tomorrow.isoformat()},
        ).json()
        entries = [
            e
            for day in pack["days"].values()
            for e in day
            if e["id"] == appt.pk
        ]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["deposit_due"], "20.00")
        self.assertEqual(entries[0]["deposit_due_label"], "$20")


class BookingDepositDefaultTests(BookingDepositPageBase):
    """No configuration at all: Mark's default — percent, 25%."""

    def test_unconfigured_salon_shows_the_default_deposit(self):
        body = self.confirm().json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["deposit_label"], "$20")
        appt = Appointment.objects.get(staff_member=self.staff)
        self.assertEqual(appt.deposit_due_amount, Decimal("20.00"))
        self.assertEqual(appt.deposit_state, Appointment.DepositState.DUE)


class BookingDepositSilentTests(BookingDepositPageBase):
    def setUp(self):
        super().setUp()
        # Silence is an explicit choice now: kind "none" is
        # the opt-out that replaces the default.
        self.policy(DepositPolicy.Kind.NONE)

    def test_none_policy_confirm_and_done_stay_silent(self):
        body = self.confirm().json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["deposit_label"], "")
        appt = Appointment.objects.get(staff_member=self.staff)
        self.assertEqual(appt.deposit_due_amount, Decimal("0.00"))
        self.assertEqual(appt.deposit_state, Appointment.DepositState.NONE)
        done = self.client.get(reverse("webui:book_done"))
        self.assertNotContains(done, "is due to hold this booking")

    def test_none_policy_pack_entry_is_blank(self):
        self.confirm()
        appt = Appointment.objects.get(staff_member=self.staff)
        pack = self.client.get(
            reverse("webui:daybook_pack"),
            {"date": self.tomorrow.isoformat()},
        ).json()
        entries = [
            e
            for day in pack["days"].values()
            for e in day
            if e["id"] == appt.pk
        ]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["deposit_due"], "")
        self.assertEqual(entries[0]["deposit_due_label"], "")


class SettingsDepositTests(BookingDepositPageBase):
    """The settings page is where the policy is configured:
    mode + value on the profile form, saved whole, and the
    saved values are what the booking flow then applies."""

    def save(self, **over):
        payload = {
            "name": "Deposit Salon",
            "timezone": "UTC",
            "currency": "USD",
        }
        payload.update(over)
        return self.client.post(reverse("webui:settings_save"), payload)

    def test_settings_page_shows_the_default_until_saved(self):
        resp = self.client.get(reverse("webui:settings"))
        self.assertContains(resp, 'name="deposit_kind"')
        self.assertContains(resp, "percent at 25%")
        self.assertEqual(resp.context["deposit_kind"], "percent")
        self.assertEqual(resp.context["deposit_value"], Decimal("25"))
        self.assertTrue(resp.context["deposit_is_default"])

    def test_save_round_trips_flat_then_percent(self):
        resp = self.save(deposit_kind="flat", deposit_value="30")
        self.assertIn("saved=1", resp.url)
        policy = DepositPolicy.objects.get(salon=self.salon)
        self.assertEqual(policy.kind, DepositPolicy.Kind.FLAT)
        self.assertEqual(policy.value, Decimal("30.00"))
        resp = self.save(deposit_kind="percent", deposit_value="10")
        self.assertIn("saved=1", resp.url)
        policy.refresh_from_db()
        self.assertEqual(policy.kind, DepositPolicy.Kind.PERCENT)
        self.assertEqual(policy.value, Decimal("10.00"))
        page = self.client.get(reverse("webui:settings"))
        self.assertFalse(page.context["deposit_is_default"])
        self.assertEqual(page.context["deposit_kind"], "percent")
        self.assertEqual(page.context["deposit_value"], Decimal("10.00"))

    def test_saved_policy_is_what_booking_applies(self):
        self.save(deposit_kind="flat", deposit_value="30")
        body = self.confirm().json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["deposit_label"], "$30")

    def test_bad_deposit_value_saves_nothing(self):
        resp = self.save(deposit_kind="percent", deposit_value="abc")
        self.assertIn("error=deposit", resp.url)
        self.assertEqual(DepositPolicy.objects.count(), 0)
        resp = self.save(deposit_kind="percent", deposit_value="-5")
        self.assertIn("error=deposit", resp.url)
        self.assertEqual(DepositPolicy.objects.count(), 0)
