"""Daybook cards share patch-test facts and pack skips render-only reads."""
from datetime import datetime, timedelta, timezone

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from bookings.models import Appointment
from clients.models import Client, PatchTestRecord
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember
from webui.models import SyncStatus


class DaybookAdvisoryReadsTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint", timezone="UTC")
        category = ServiceCategory.objects.create(salon=self.salon, name="Colour")
        service = Service.objects.create(
            category=category, name="Full Colour", service_minutes=60,
            requires_patch_test=True,
        )
        stylist = StaffMember.objects.create(salon=self.salon, display_name="Stylist")
        self.start = datetime(2025, 6, 5, 9, tzinfo=timezone.utc)
        self.appointments = []
        for index in range(3):
            guest = Client.objects.create(salon=self.salon, first_name=f"Guest {index}")
            start = self.start + timedelta(hours=index)
            self.appointments.append(Appointment.objects.create(
                client=guest, staff_member=stylist, service=service,
                start=start, end=start + timedelta(hours=1),
            ))
        day = self.start.date()
        for index, expiry in ((0, day - timedelta(days=1)), (2, day)):
            PatchTestRecord.objects.create(
                client=self.appointments[index].client,
                performed_on=day - timedelta(days=30), expires_on=expiry, result="clear",
            )
        SyncStatus.objects.create(salon=self.salon, snapshot_seq=7)

    def test_fragment_batches_grid_and_rail_patch_tests_together(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                reverse("webui:daybook_fragment"), {"date": self.start.date().isoformat()},
            )
        self.assertEqual(response.status_code, 200)
        patch_test_reads = [query for query in queries if 'FROM "clients_patchtestrecord"' in query["sql"]]
        self.assertEqual(len(patch_test_reads), 1)
        self.assertEqual(response.context["sync_status"]["snapshot_seq"], 7)
        cards = response.context["rail_data"]
        self.assertEqual(cards[self.appointments[0].pk]["patch_test_label"], "Patch test expired")
        self.assertEqual(cards[self.appointments[1].pk]["patch_test_label"], "No patch test on file")
        self.assertFalse(cards[self.appointments[2].pk]["patch_test_flag"])

    def test_pack_skips_sync_status_card_query(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                reverse("webui:daybook_pack"), {"date": self.start.date().isoformat()},
            )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(any('FROM "webui_syncstatus"' in query["sql"] for query in queries))
