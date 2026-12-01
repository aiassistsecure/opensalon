from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from bookings.models import Appointment
from checkout.models import FeeReviewEntry, NoShowFeePolicy
from checkout.noshow_fees import queue_fee_for_appointment
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory, ServicePrice, StaffLevel
from team.models import StaffMember


class NoShowFeeTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="NSF Salon", timezone="UTC")
        self.client = Client.objects.create(
            salon=self.salon, first_name="Test", last_name="Guest")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(category=cat, name="Cut", service_minutes=60)
        self.level = StaffLevel.objects.create(salon=self.salon, name="L1")
        ServicePrice.objects.create(
            service=self.service, staff_level=self.level,
            amount=Decimal("100.00"))
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist", staff_level=self.level)
        self.now = timezone.now()

    def policy(self, **kw):
        defaults = dict(
            salon=self.salon, no_show_enabled=True,
            no_show_kind=NoShowFeePolicy.Kind.FLAT,
            no_show_value=Decimal("25.00"), late_cancel_enabled=True,
            late_cancel_kind=NoShowFeePolicy.Kind.PERCENT,
            late_cancel_value=Decimal("50.00"), late_cancel_cutoff_hours=24)
        defaults.update(kw)
        return NoShowFeePolicy.objects.create(**defaults)

    def appt(self, status, start=None, **kw):
        start = start or (self.now - timedelta(hours=1))
        return Appointment.objects.create(
            client=self.client, staff_member=self.staff,
            service=self.service, start=start,
            end=start + timedelta(hours=1), status=status, **kw)

    def test_flat_no_show_fee(self):
        p = self.policy()
        self.assertEqual(p.fee_for("no_show", Decimal("100.00")), Decimal("25.00"))

    def test_percent_late_cancel_fee(self):
        p = self.policy()
        self.assertEqual(p.fee_for("late_cancel", Decimal("100.00")), Decimal("50.00"))

    def test_percent_rounding_and_flat_cap(self):
        p = self.policy(no_show_kind=NoShowFeePolicy.Kind.PERCENT,
                        no_show_value=Decimal("33.00"),
                        late_cancel_kind=NoShowFeePolicy.Kind.FLAT,
                        late_cancel_value=Decimal("150.00"))
        self.assertEqual(p.fee_for("no_show", Decimal("10.01")), Decimal("3.30"))
        self.assertEqual(p.fee_for("late_cancel", Decimal("100.00")), Decimal("100.00"))

    def test_queue_no_show_entry(self):
        self.policy()
        a = self.appt(Appointment.Status.NO_SHOW)
        e = queue_fee_for_appointment(a)
        self.assertIsNotNone(e)
        self.assertEqual((e.fee_type, e.status, e.proposed_amount),
                         ("no_show", "pending", Decimal("25.00")))
        self.assertEqual((e.client, e.appointment, e.service_total),
                         (self.client, a, Decimal("100.00")))
        self.assertIsNone(e.decided_at); self.assertEqual(e.decided_by, "")

    def test_queue_late_cancel_entry_inside_cutoff(self):
        self.policy()
        start = self.now + timedelta(hours=4)
        a = self.appt(Appointment.Status.CANCELLED, start=start)
        e = queue_fee_for_appointment(a, at=self.now)
        self.assertIsNotNone(e)
        self.assertEqual((e.fee_type, e.proposed_amount),
                         ("late_cancel", Decimal("50.00")))

    def test_no_entry_outside_cutoff(self):
        self.policy()
        a = self.appt(Appointment.Status.CANCELLED,
                      start=self.now + timedelta(hours=48))
        self.assertIsNone(queue_fee_for_appointment(a, at=self.now))
        self.assertEqual(FeeReviewEntry.objects.count(), 0)

    def test_no_entry_when_disabled_or_no_policy(self):
        a = self.appt(Appointment.Status.NO_SHOW)
        self.assertIsNone(queue_fee_for_appointment(a))  # no policy row
        self.policy(no_show_enabled=False)
        self.assertIsNone(queue_fee_for_appointment(a))
        self.assertEqual(FeeReviewEntry.objects.count(), 0)

    def test_idempotent_remarking(self):
        self.policy()
        a = self.appt(Appointment.Status.NO_SHOW)
        first = queue_fee_for_appointment(a)
        second = queue_fee_for_appointment(a)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(FeeReviewEntry.objects.count(), 1)

    def test_price_override_is_service_total(self):
        self.policy()
        a = self.appt(Appointment.Status.NO_SHOW,
                      price_override=Decimal("40.00"))
        e = queue_fee_for_appointment(a)
        # flat 25 capped by nothing; percent would use 40 -- flat here
        self.assertEqual(e.service_total, Decimal("40.00"))


class SalonDataRoundTripTests(NoShowFeeTests):
    def test_policy_and_queue_round_trip(self):
        import io, json, tempfile
        from django.core.management import call_command
        self.policy()
        a = self.appt(Appointment.Status.NO_SHOW)
        queue_fee_for_appointment(a)
        fh = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        fh.close()
        call_command("export_salon_data", fh.name, stdout=io.StringIO())
        with open(fh.name, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["counts"]["noshow_fee_policies"], 1)
        self.assertEqual(data["counts"]["fee_review_entries"], 1)
        self.assertEqual(data["fee_review_entries"][0]["proposed_amount"], "25.00")
        FeeReviewEntry.objects.all().delete()
        NoShowFeePolicy.objects.all().delete()
        call_command("import_salon_data", fh.name, stdout=io.StringIO())
        p = NoShowFeePolicy.objects.get(salon=self.salon)
        self.assertEqual((p.no_show_value, p.late_cancel_cutoff_hours),
                         (Decimal("25.00"), 24))
        e = FeeReviewEntry.objects.get()
        self.assertEqual((e.fee_type, e.proposed_amount, e.status),
                         ("no_show", Decimal("25.00"), "pending"))
        self.assertEqual(e.appointment_id, a.pk)
