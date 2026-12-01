import io
import json
import os
import tempfile
from datetime import timedelta
from decimal import Decimal

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from bookings.models import Appointment
from checkout.models import Sale, SaleItem
from clients.models import Client
from messaging.adapters import SmsAdapter, SmsResult
from messaging.models import ReviewRequest
from messaging.review_requests import send_review_request, send_review_requests
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember


class FakeSmsAdapter(SmsAdapter):
    name = "fake"

    def __init__(self, success=True):
        self.calls = []
        self.success = success

    def send_sms(self, to, body):
        self.calls.append((to, body))
        if not self.success:
            return SmsResult(success=False, status="failed",
                             message="adapter_failed")
        return SmsResult(success=True, status="sent", reference="fake-1")


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="salon@example.com",
)
class ReviewRequestTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        category = ServiceCategory.objects.create(
            salon=self.salon, name="Haircuts")
        self.service = Service.objects.create(
            category=category, name="Haircut", service_minutes=45)

    def _sale(self, appointment=False, **client_kwargs):
        defaults = dict(
            salon=self.salon, first_name="Test", last_name="Example",
            phone="555-0100", email="client@example.com",
            email_opt_in=False, sms_opt_in=False)
        defaults.update(client_kwargs)
        client = Client.objects.create(**defaults)
        sale = Sale.objects.create(
            salon=self.salon, client=client, status=Sale.Status.COMPLETED,
            completed_at=timezone.now())
        appt = None
        if appointment:
            now = timezone.now()
            appt = Appointment.objects.create(
                client=client, staff_member=self.staff,
                service=self.service, start=now,
                end=now + timedelta(minutes=45),
                status=Appointment.Status.COMPLETED)
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.SERVICE, service=self.service,
            appointment=appt, unit_price=Decimal("50.00"))
        return sale

    def test_opted_in_email_sends_and_tracks(self):
        sale = self._sale(email_opt_in=True, appointment=True)
        row = send_review_request(sale, channel="email")
        self.assertEqual(row.status, ReviewRequest.Status.SENT)
        self.assertIsNotNone(row.sent_at)
        self.assertEqual(row.client, sale.client)
        self.assertEqual(row.appointment, sale.items.first().appointment)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["client@example.com"])
        self.assertEqual(mail.outbox[0].from_email, "salon@example.com")

    def test_email_opt_out_never_sends_but_tracks_skip(self):
        sale = self._sale(email_opt_in=False)
        row = send_review_request(sale, channel="email")
        self.assertEqual(row.status, ReviewRequest.Status.SKIPPED_OPT_OUT)
        self.assertIsNone(row.sent_at)
        self.assertEqual(len(mail.outbox), 0)

    def test_sms_respects_sms_opt_in_separately(self):
        sale = self._sale(email_opt_in=True, sms_opt_in=False)
        adapter = FakeSmsAdapter()
        row = send_review_request(sale, channel="sms", adapter=adapter)
        self.assertEqual(row.status, ReviewRequest.Status.SKIPPED_OPT_OUT)
        self.assertEqual(adapter.calls, [])
        sale2 = self._sale(email_opt_in=False, sms_opt_in=True,
                           email="two@example.com")
        row2 = send_review_request(sale2, channel="sms", adapter=adapter)
        self.assertEqual(row2.status, ReviewRequest.Status.SENT)
        self.assertEqual(row2.detail, "fake-1")
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(adapter.calls[0][0], "555-0100")

    def test_sms_adapter_failure_tracks_failed(self):
        sale = self._sale(sms_opt_in=True)
        row = send_review_request(
            sale, channel="sms", adapter=FakeSmsAdapter(success=False))
        self.assertEqual(row.status, ReviewRequest.Status.FAILED)
        self.assertIsNone(row.sent_at)

    def test_duplicate_completion_never_resends(self):
        sale = self._sale(email_opt_in=True, sms_opt_in=True)
        adapter = FakeSmsAdapter()
        first = send_review_requests(sale, adapter=adapter)
        second = send_review_requests(sale, adapter=adapter)
        self.assertEqual([r.pk for r in first], [r.pk for r in second])
        self.assertEqual(ReviewRequest.objects.filter(sale=sale).count(), 2)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(len(adapter.calls), 1)

    def test_open_sale_refused_and_response_fields_start_null(self):
        sale = self._sale(email_opt_in=True)
        sale.status = Sale.Status.OPEN
        sale.save()
        with self.assertRaises(ValueError):
            send_review_request(sale, channel="email")
        sale.status = Sale.Status.COMPLETED
        sale.save()
        row = send_review_request(sale, channel="email")
        self.assertEqual(row.review_url, "")
        self.assertIsNone(row.review_rating)

    def test_salon_data_round_trip_preserves_review_requests(self):
        sale = self._sale(email_opt_in=True, sms_opt_in=True)
        send_review_requests(sale, adapter=FakeSmsAdapter())
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "data.json")
            call_command("export_salon_data", path, stdout=io.StringIO())
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertEqual(data["counts"]["review_requests"], 2)
            ReviewRequest.objects.all().delete()
            call_command("import_salon_data", path, stdout=io.StringIO())
        rows = list(ReviewRequest.objects.filter(sale=sale)
                    .order_by("channel"))
        self.assertEqual([r.channel for r in rows], ["email", "sms"])
        for row in rows:
            self.assertEqual(row.status, ReviewRequest.Status.SENT)
            self.assertIsNotNone(row.sent_at)
            self.assertEqual(row.client, sale.client)
        self.assertEqual(rows[1].detail, "fake-1")
