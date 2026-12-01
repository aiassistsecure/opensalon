"""Gap detection for one stylist's day book.

Pure service module — no views, no UI, nothing stored. Derived
only from existing records (one source of truth): the stylist's
rostered window for the day, their appointments, and their breaks.

A *gap* is a hole inside the rostered window that is not covered
by an appointment or a break and is at least ``threshold_minutes``
long (default 30). Gaps are returned in start order, each with
its start, end, duration in whole minutes, and an estimated value.

Busy time follows the book's own conventions, with one deliberate
extension: ``bookings.availability`` excludes cancelled
appointments from busy time, and breaks block time exactly as
appointments do. A no-show is excluded here too — unlike a merely
booked appointment, a no-show's chair time is in fact empty, and
finding time that can be re-sold is the entire point of gap
detection. Every other status (booked, confirmed, arrived,
in-service, completed) blocks its span.

Value estimate: a gap is worth what the stylist's chair time
earns per minute. The rate is derived from the day's own counted
appointments: each appointment's resolved price — its
``price_override`` when the desk set one, otherwise the active
``ServicePrice`` for (service, the stylist's staff level), the
same resolution ``bookings.export`` applies — divided by its
duration, summed as total resolved value over total priced
minutes. When the day carries no priced appointment, the rate
falls back to the salon-wide average over active price-book
rows (``ServicePrice.amount / Service.total_minutes``). When
neither source exists the estimate is honestly ``None`` rather
than an invented number. Estimates are cent-quantized Decimals,
never floats.
"""
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal

from bookings.availability import _merge, _subtract, _tz
from bookings.models import Appointment, Break
from saloncore.models import Service, ServicePrice
from team.availability import roster_availability

__all__ = ["Gap", "find_gaps", "detect_gaps"]

_CENT = Decimal("0.01")
DEFAULT_THRESHOLD_MINUTES = 30

# Statuses whose span is NOT busy for gap purposes: the guest is
# not in the chair, so the time is a hole like any other.
_NON_BLOCKING = (Appointment.Status.CANCELLED, Appointment.Status.NO_SHOW)


@dataclass(frozen=True)
class Gap:
    staff_member: object = None
    start: datetime = None
    end: datetime = None
    estimated_value: Decimal = None

    @property
    def staff_member_id(self):
        return self.staff_member.pk if self.staff_member else None

    @property
    def duration_minutes(self):
        if self.start is None or self.end is None:
            return 0
        return (self.end - self.start) // timedelta(minutes=1)

    def as_dict(self):
        return {
            "staff_member_id": self.staff_member_id,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "duration_minutes": self.duration_minutes,
            "estimated_value": (
                str(self.estimated_value)
                if self.estimated_value is not None else None
            ),
        }


def _resolved_price(appt):
    """The appointment's price: desk override, else the book."""
    if appt.price_override is not None:
        return appt.price_override
    if appt.service_id is None or appt.staff_member.staff_level_id is None:
        return None
    row = ServicePrice.objects.filter(
        service_id=appt.service_id,
        staff_level_id=appt.staff_member.staff_level_id,
        active=True,
    ).first()
    return row.amount if row is not None else None


def _day_rate(appointments):
    """Value per minute from the day's counted appointments."""
    total_value = Decimal("0")
    total_minutes = 0
    for appt in appointments:
        minutes = (appt.end - appt.start) // timedelta(minutes=1)
        if minutes <= 0:
            continue
        price = _resolved_price(appt)
        if price is None:
            continue
        total_value += price
        total_minutes += minutes
    if total_minutes:
        return total_value / total_minutes
    return None


def _salon_rate(salon):
    """Fallback rate: salon-wide average price-book value/minute."""
    total_value = Decimal("0")
    total_minutes = 0
    services = {
        s.pk: s for s in Service.objects.filter(
            category__salon=salon, active=True)
    }
    for row in ServicePrice.objects.filter(active=True):
        service = services.get(row.service_id)
        if service is None or not service.total_minutes:
            continue
        total_value += row.amount
        total_minutes += service.total_minutes
    if total_minutes:
        return total_value / total_minutes
    return None


def find_gaps(staff_member, day, threshold_minutes=DEFAULT_THRESHOLD_MINUTES):
    """Return the ordered gaps in ``staff_member``'s book on ``day``.

    Args:
        staff_member: a ``team.StaffMember``; ``None`` (or an
            unrostered / off day) returns ``[]``.
        day: a ``datetime.date``; a datetime is reduced to its
            date in the salon timezone.
        threshold_minutes: minimum gap length to report. The
            default is 30; ``None`` means the default, and a
            value <= 0 reports every positive-length hole.

    Returns:
        list of :class:`Gap`, ordered by start, each inside the
        rostered window (day boundaries are the window's own —
        appointments spilling past it are clipped to it).
    """
    if staff_member is None or day is None:
        return []
    if threshold_minutes is None:
        threshold_minutes = DEFAULT_THRESHOLD_MINUTES
    salon = staff_member.salon
    tz = _tz(salon)
    if isinstance(day, datetime):
        day = day.astimezone(tz).date() if day.tzinfo else day.date()
    day_start = datetime.combine(day, time.min, tzinfo=tz)
    day_end = day_start + timedelta(days=1)

    roster = roster_availability(staff_member, day)
    windows = [(i.start, i.end) for i in roster.intervals]
    if not windows:
        return []

    appointments = list(
        Appointment.objects.filter(
            staff_member=staff_member,
            start__lt=day_end, end__gt=day_start,
        ).exclude(status__in=_NON_BLOCKING).order_by("start", "pk")
    )
    busy = [(a.start, a.end) for a in appointments]
    busy += [
        (b.start, b.end)
        for b in Break.objects.filter(
            staff_member=staff_member,
            start__lt=day_end, end__gt=day_start,
        )
    ]

    free = _subtract(_merge(windows), _merge(busy))
    rate = _day_rate(appointments)
    if rate is None:
        rate = _salon_rate(salon)

    gaps = []
    for start, end in free:
        minutes = (end - start) // timedelta(minutes=1)
        if minutes <= 0 or minutes < threshold_minutes:
            continue
        value = None
        if rate is not None:
            value = (rate * minutes).quantize(_CENT)
        gaps.append(Gap(
            staff_member=staff_member, start=start, end=end,
            estimated_value=value,
        ))
    return gaps


def detect_gaps(staff_member, day, threshold_minutes=DEFAULT_THRESHOLD_MINUTES):
    """Alias for :func:`find_gaps`."""
    return find_gaps(staff_member, day, threshold_minutes)
