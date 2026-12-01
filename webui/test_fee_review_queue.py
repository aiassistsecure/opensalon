"""NSF-2 fee review queue page.

Pins: only pending entries for the page's salon are listed,
each with the client's real history (completed visits,
no-shows, late-cancel fee entries); approve / waive / reduce
record only status, final_amount, decided_at, decided_by on
the entry — never a charge; a decided entry cannot be
re-decided; and an approved decision round-trips through the
existing salon_data fee_review_entries section.
"""
import datetime
import io
import json
import tempfile
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from checkout.models import FeeReviewEntry
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember


class FeeReviewQueueTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Fee Salon", timezone="UTC")
        self.other = Salon.objects.create(name="Other Salon", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Dana Stylist")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=cat, name="Cut", service_minutes=60)
        self.guest = Client.objects.create(
            salon=self.salon, first_name="Robin", last_name="Guest")
        self.now = timezone.now()

    def appt(self, status, client=None, salon_staff=None, days_ago=1):
        start = self.now - datetime.timedelta(days=days_ago)
        return Appointment.objects.create(
            client=client or self.guest,
            staff_member=salon_staff or self.staff,
            service=self.service, start=start,
            end=start + datetime.timedelta(hours=1), status=status)

    def entry(self, appt=None, client=None, salon=None, **kw):
        appt = appt or self.appt(Appointment.Status.NO_SHOW)
        defaults = dict(
            salon=salon or self.salon, client=client or self.guest,
            appointment=appt, fee_type=FeeReviewEntry.FeeType.NO_SHOW,
            service_total=Decimal("100.00"),
            proposed_amount=Decimal("25.00"))
        defaults.update(kw)
        return FeeReviewEntry.objects.create(**defaults)

    def decide_url(self, entry):
        return reverse("webui:fee_review_decide", args=[entry.pk])

    def test_queue_lists_pending_with_client_history(self):
        # History: 2 completed visits, the no-show itself, and a
        # prior late-cancel fee entry for this client.
        self.appt(Appointment.Status.COMPLETED, days_ago=10)
        self.appt(Appointment.Status.COMPLETED, days_ago=5)
        pending = self.entry()
        late_appt = self.appt(Appointment.Status.CANCELLED, days_ago=3)
        self.entry(appt=late_appt, fee_type=FeeReviewEntry.FeeType.LATE_CANCEL,
                   status=FeeReviewEntry.Status.APPROVED,
                   final_amount=Decimal("10.00"))
        decided = self.entry(
            appt=self.appt(Appointment.Status.NO_SHOW, days_ago=2),
            status=FeeReviewEntry.Status.WAIVED,
            final_amount=Decimal("0.00"))
        other_client = Client.objects.create(
            salon=self.other, first_name="Pat", last_name="Elsewhere")
        other_staff = StaffMember.objects.create(
            salon=self.other, display_name="Other Stylist")
        self.entry(client=other_client, salon=self.other,
                   appt=self.appt(Appointment.Status.NO_SHOW,
                                  client=other_client,
                                  salon_staff=other_staff))

        response = self.client.get(reverse("webui:fee_review"))
        self.assertEqual(response.status_code, 200)
        rows = response.context["rows"]
        self.assertEqual([r["entry"].pk for r in rows], [pending.pk])
        self.assertEqual(
            rows[0]["history"],
            {"visits": 2, "no_shows": 2, "late_cancels": 1})
        self.assertContains(response, "Robin Guest")
        self.assertContains(response, "$25.00")
        self.assertNotContains(response, "Pat Elsewhere")
        self.assertNotEqual(decided.pk, pending.pk)

    def test_approve_records_decision_only(self):
        entry = self.entry()
        response = self.client.post(self.decide_url(entry),
                                    {"action": "approve"})
        self.assertEqual(response.status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.status, FeeReviewEntry.Status.APPROVED)
        self.assertEqual(entry.final_amount, Decimal("25.00"))
        self.assertIsNotNone(entry.decided_at)
        self.assertEqual(entry.decided_by, "Desk")
        rows = self.client.get(reverse("webui:fee_review")).context["rows"]
        self.assertEqual(rows, [])

    def test_waive_records_zero_final_amount(self):
        entry = self.entry()
        self.client.post(self.decide_url(entry), {"action": "waive"})
        entry.refresh_from_db()
        self.assertEqual(
            (entry.status, entry.final_amount),
            (FeeReviewEntry.Status.WAIVED, Decimal("0.00")))
        self.assertIsNotNone(entry.decided_at)

    def test_reduce_records_given_amount(self):
        entry = self.entry()
        self.client.post(self.decide_url(entry),
                         {"action": "reduce", "final_amount": "10.50"})
        entry.refresh_from_db()
        self.assertEqual(
            (entry.status, entry.final_amount),
            (FeeReviewEntry.Status.REDUCED, Decimal("10.50")))

    def test_reduce_rejects_invalid_amounts_and_stays_pending(self):
        for bad in ("-1", "25.01", "abc", ""):
            entry = self.entry(
                appt=self.appt(Appointment.Status.NO_SHOW))
            self.client.post(self.decide_url(entry),
                             {"action": "reduce", "final_amount": bad})
            entry.refresh_from_db()
            self.assertEqual(entry.status, FeeReviewEntry.Status.PENDING)
            self.assertIsNone(entry.final_amount)
            self.assertIsNone(entry.decided_at)

    def test_decided_entry_cannot_be_redecided(self):
        entry = self.entry(status=FeeReviewEntry.Status.APPROVED,
                           final_amount=Decimal("25.00"),
                           decided_by="Earlier", decided_at=self.now)
        response = self.client.post(self.decide_url(entry),
                                    {"action": "waive"})
        self.assertEqual(response.status_code, 404)
        entry.refresh_from_db()
        self.assertEqual(
            (entry.status, entry.final_amount, entry.decided_by),
            (FeeReviewEntry.Status.APPROVED, Decimal("25.00"), "Earlier"))

    def test_other_salon_entry_is_not_decidable(self):
        other_client = Client.objects.create(
            salon=self.other, first_name="Pat", last_name="Elsewhere")
        other_staff = StaffMember.objects.create(
            salon=self.other, display_name="Other Stylist")
        entry = self.entry(
            client=other_client, salon=self.other,
            appt=self.appt(Appointment.Status.NO_SHOW, client=other_client,
                           salon_staff=other_staff))
        response = self.client.post(self.decide_url(entry),
                                    {"action": "approve"})
        self.assertEqual(response.status_code, 404)
        entry.refresh_from_db()
        self.assertEqual(entry.status, FeeReviewEntry.Status.PENDING)

    def test_approved_decision_exports_via_salon_data(self):
        entry = self.entry()
        self.client.post(self.decide_url(entry), {"action": "approve"})
        fh = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        fh.close()
        call_command("export_salon_data", fh.name, stdout=io.StringIO())
        with open(fh.name, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["counts"]["fee_review_entries"], 1)
        row = data["fee_review_entries"][0]
        self.assertEqual(row["id"], entry.pk)
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["final_amount"], "25.00")
        self.assertEqual(row["decided_by"], "Desk")
        self.assertIsNotNone(row["decided_at"])
