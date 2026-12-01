"""Rewind (RW-1): a read-only day book AS OF a past timestamp.

What the recorded data can and cannot support — stated plainly,
because this view must never fake history:

The appointment book carries no field-level audit log. An
``Appointment`` records only ``created_at`` / ``updated_at`` (the
one append-only audit in the codebase, ``saloncore.PriceChange``,
covers service prices, not appointments). True point-in-time
reconstruction of an appointment's earlier status or times is
therefore IMPOSSIBLE with existing data, and this module does
not pretend otherwise. What IS recorded, and what this view is
built over:

- An appointment existed as of ``as_of`` iff ``created_at <= as_of``.
  Appointments created after the moment are excluded.
- An appointment whose ``updated_at > as_of`` has changed since
  the moment; its start/end/status shown here are its CURRENT
  values, and the entry is flagged ``changed_since`` so the desk
  can see the caveat instead of trusting a false snapshot.
- Cancelled appointments follow the ordinary day book rule
  (``bookings.daybook`` excludes them); an appointment cancelled
  after ``as_of`` is likewise absent, under the same caveat.

The restore half is a stub by design: :func:`record_restore_intent`
records that a restore to ``as_of`` was confirmed for a day (a
``RewindRestoreRequest`` row — operator/system state, not
salon-entered data, so it is deliberately not a salon_data
section; precedent: ``SignedLinkToken``). It performs NO restore
and mutates no appointment, ever.
"""
from dataclasses import dataclass
from datetime import datetime

from django.utils import timezone

from bookings.daybook import blocks_for_day, day_appointments, load_day_appointments
from bookings.models import Appointment, RewindRestoreRequest
from team.models import StaffMember

LIMITATION = (
    "Rewind shows appointments recorded by the chosen moment. "
    "Appointments changed after that moment show their current "
    "details and are flagged; earlier values were not recorded "
    "and cannot be reconstructed."
)

__all__ = [
    "LIMITATION",
    "RewindEntry",
    "RewindView",
    "parse_as_of",
    "record_restore_intent",
    "rewind_view",
]


@dataclass(frozen=True)
class RewindEntry:
    appointment_id: int
    changed_since: bool


@dataclass(frozen=True)
class RewindView:
    day: object
    as_of: datetime
    columns: tuple
    entries: tuple
    limitation: str = LIMITATION

    @property
    def changed_count(self):
        return sum(1 for e in self.entries if e.changed_since)


def parse_as_of(raw, tz):
    """Parse an ISO timestamp; naive values are read in ``tz``.

    Empty/invalid input falls back to now — the caller renders
    the present book, which is always a safe rewind target.
    """
    if raw:
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=tz)
            return parsed
    return timezone.now()


def rewind_view(salon, day, as_of):
    """The day book for ``day`` as recorded at ``as_of`` (read-only)."""
    members = list(StaffMember.objects.filter(salon=salon, active=True))
    from bookings.daybook import _day_bounds

    _, day_start, day_end = _day_bounds(salon, day)
    rows = load_day_appointments(
        day_appointments(members, day_start, day_end).filter(
            created_at__lte=as_of
        )
    )
    columns = blocks_for_day(salon, day, appointments=rows, members=members)
    entries = tuple(
        RewindEntry(
            appointment_id=a.pk,
            changed_since=a.updated_at is not None and a.updated_at > as_of,
        )
        for a in rows
    )
    return RewindView(day=day, as_of=as_of, columns=tuple(columns), entries=entries)


def record_restore_intent(salon, day, as_of):
    """Record a confirmed restore intent. Performs NO restore.

    Returns the ``RewindRestoreRequest`` row. No appointment,
    break, or any other salon record is read for writing or
    mutated here — restoring is out of scope for RW-1.
    """
    return RewindRestoreRequest.objects.create(
        salon=salon, day=day, as_of=as_of
    )
