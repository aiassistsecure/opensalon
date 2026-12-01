"""SYNC-3: sync status card on the day book.

Fed only by the real ``webui.SyncStatus`` row for the salon (the
sync snapshot contract's ``generated_at`` / ``snapshot_seq`` /
door state). No row means the honest empty state: no snapshot yet,
door closed.
"""

import datetime

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from saloncore.models import Salon
from webui.models import SyncStatus

UTC = datetime.timezone.utc


class SyncStatusCardTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")

    def _get(self):
        return self.client.get(reverse("webui:daybook"))

    def test_empty_state_when_no_status_row(self):
        resp = self._get()
        self.assertContains(resp, "Sync status")
        self.assertContains(resp, "No snapshot yet")
        self.assertContains(resp, "Booking door: Closed")
        self.assertFalse(resp.context["sync_status"]["has_snapshot"])
        self.assertFalse(resp.context["sync_status"]["door_open"])

    def test_card_renders_snapshot_and_open_door(self):
        when = datetime.datetime(2026, 11, 30, 15, 0, tzinfo=UTC)
        SyncStatus.objects.create(
            salon=self.salon, last_snapshot_at=when, snapshot_seq=1042,
            door_open=True, door_reason="")
        resp = self._get()
        self.assertContains(resp, "Last snapshot:")
        self.assertContains(resp, "Snapshot #1042")
        self.assertContains(resp, "Booking door: Open")
        self.assertEqual(resp.context["sync_status"]["snapshot_seq"], 1042)

    def test_card_renders_closed_door_reason(self):
        when = timezone.now() - datetime.timedelta(minutes=10)
        SyncStatus.objects.create(
            salon=self.salon, last_snapshot_at=when, snapshot_seq=7,
            door_open=False, door_reason="Snapshot stale")
        resp = self._get()
        self.assertContains(resp, "Snapshot #7")
        self.assertContains(resp, "Booking door: Closed — Snapshot stale")

    def test_one_status_row_per_salon(self):
        SyncStatus.objects.create(salon=self.salon, snapshot_seq=1)
        with self.assertRaises(Exception):
            SyncStatus.objects.create(salon=self.salon, snapshot_seq=2)
