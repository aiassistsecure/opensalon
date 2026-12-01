"""Web UI-owned state.

SYNC-3 choice: ``SyncStatus`` lives in ``webui`` (not ``bookings``)
because it is presentation/desk state about the availability-sync
bridge — the day book renders it, and no booking rule reads it.
Field names follow the sync snapshot contract: a snapshot carries
``generated_at`` (stored here as ``last_snapshot_at``) and a
per-salon monotonically increasing ``snapshot_seq``; the booking
door is open only while a fresh snapshot exists, and closes with a
plain-language ``door_reason`` (e.g. snapshot stale).

This is system-generated sync state, not salon-entered data, so it
is not a ``salon_data`` export section.
"""

from django.db import models

from saloncore.models import Salon


class SyncStatus(models.Model):
    """Single-row-per-salon sync status for the day book card."""

    salon = models.OneToOneField(
        Salon, on_delete=models.CASCADE, related_name="sync_status")
    last_snapshot_at = models.DateTimeField(null=True, blank=True)
    snapshot_seq = models.PositiveBigIntegerField(default=0)
    door_open = models.BooleanField(default=False)
    door_reason = models.CharField(max_length=200, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "sync status"
        verbose_name_plural = "sync statuses"

    def __str__(self):
        state = "open" if self.door_open else "closed"
        return f"Sync for {self.salon} (seq {self.snapshot_seq}, door {state})"

    @classmethod
    def card_for(cls, salon):
        """Card dict for the day book; honest empty state when absent."""
        status = cls.objects.filter(salon=salon).first() if salon else None
        if status is None:
            return {
                "has_snapshot": False,
                "last_snapshot_label": "No snapshot yet",
                "snapshot_seq": None,
                "door_open": False,
                "door_label": "Closed",
                "door_reason": "No snapshot yet",
            }
        return {
            "has_snapshot": status.last_snapshot_at is not None,
            "last_snapshot_label": (
                status.last_snapshot_at.strftime("%b %d, %Y %I:%M %p")
                if status.last_snapshot_at else "No snapshot yet"),
            "snapshot_seq": status.snapshot_seq,
            "door_open": status.door_open,
            "door_label": "Open" if status.door_open else "Closed",
            "door_reason": status.door_reason or (
                "" if status.door_open else "No reason recorded"),
        }
