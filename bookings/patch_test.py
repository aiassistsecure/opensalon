"""DF-2: advisory patch-test flags for appointments at the desk.

A service may require a patch test (``Service.requires_patch_test``,
e.g. colour services). An appointment for such a service is flagged
when its client has no patch test current on the appointment's date
(DF-1: :class:`clients.models.PatchTestRecord.is_current`).

Advisory only, by design: this module never blocks, cancels, or
mutates a booking. It only answers the desk's question — *show me
the appointments I should raise a patch test for*.
"""
from dataclasses import dataclass

from clients.models import PatchTestRecord

__all__ = [
    "PatchTestFlag", "appointment_patch_test_flag",
    "patch_test_flags_for",
]

REASON_MISSING = "missing"
REASON_EXPIRED = "expired"


@dataclass(frozen=True)
class PatchTestFlag:
    appointment_id: object
    client_id: object
    service_id: object
    reason: str  # REASON_MISSING (no record) or REASON_EXPIRED
    latest_expires_on: object = None

    @property
    def label(self):
        if self.reason == REASON_EXPIRED:
            return "Patch test expired"
        return "No patch test on file"

    def as_dict(self):
        return {
            "appointment_id": self.appointment_id,
            "client_id": self.client_id,
            "service_id": self.service_id,
            "reason": self.reason,
            "label": self.label,
            "latest_expires_on": self.latest_expires_on,
            "advisory_only": True,
        }


def _flag_for(appointment, records, on_date):
    service = appointment.service
    if service is None or not service.requires_patch_test:
        return None
    records = list(records)
    if any(r.is_current(on_date) for r in records):
        return None
    if records:
        latest = max(records, key=lambda r: r.expires_on)
        return PatchTestFlag(
            appointment_id=appointment.pk, client_id=appointment.client_id,
            service_id=service.pk, reason=REASON_EXPIRED,
            latest_expires_on=latest.expires_on)
    return PatchTestFlag(
        appointment_id=appointment.pk, client_id=appointment.client_id,
        service_id=service.pk, reason=REASON_MISSING)


def appointment_patch_test_flag(appointment, on_date=None):
    """Flag for one appointment, or None when no flag applies.

    ``on_date`` defaults to the appointment's own (local date of
    its start is the caller's concern; here ``start.date()``).
    """
    if appointment.service is None or not appointment.service.requires_patch_test:
        return None
    if on_date is None:
        on_date = appointment.start.date()
    records = PatchTestRecord.objects.filter(client_id=appointment.client_id)
    return _flag_for(appointment, records, on_date)


def patch_test_flags_for(appointments):
    """Map appointment pk -> PatchTestFlag for an iterable of appointments.

    One patch-test query for all flagged-candidate clients; no
    query at all when no appointment's service requires a test.
    """
    appointments = list(appointments)
    candidates = [
        a for a in appointments
        if a.service is not None and a.service.requires_patch_test
    ]
    if not candidates:
        return {}
    by_client = {}
    for record in PatchTestRecord.objects.filter(
            client_id__in={a.client_id for a in candidates}):
        by_client.setdefault(record.client_id, []).append(record)
    flags = {}
    for appt in candidates:
        flag = _flag_for(
            appt, by_client.get(appt.client_id, ()), appt.start.date())
        if flag is not None:
            flags[appt.pk] = flag
    return flags
