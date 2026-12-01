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
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal

from bookings.availability import _merge, _subtract, _tz
from bookings.models import Appointment, Break
from saloncore.models import Service, ServicePrice
from team.models import RosterPattern, ShiftOverride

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


def gaps_for_days(salon, members, days, threshold_minutes=DEFAULT_THRESHOLD_MINUTES):
    """Compute rostered gaps with bounded reads across all requested stylists."""
    days = sorted(set(days))
    members = [m for m in members if m.active]
    if not members or not days:
        return {}
    tz = _tz(salon)
    overrides = {(r.staff_member_id, r.date): r for r in
                 ShiftOverride.objects.filter(staff_member__in=members, date__in=days)}
    patterns = defaultdict(list)
    for row in RosterPattern.objects.filter(
        staff_member__in=members, active=True, weekday__in={day.weekday() for day in days}
    ):
        patterns[row.staff_member_id, row.weekday].append(row)
    windows = {}
    for member in members:
        for day in days:
            shifts = patterns[member.pk, day.weekday()]
            override = overrides.get((member.pk, day))
            if override is not None:
                shifts = [] if override.is_off else [override]
            if shifts:
                windows[member.pk, day] = _merge([
                    (datetime.combine(day, r.start_time, tz), datetime.combine(day, r.end_time, tz))
                    for r in shifts
                ])
    if not windows:
        return {}
    start = datetime.combine(days[0], time.min, tz)
    end = datetime.combine(days[-1] + timedelta(days=1), time.min, tz)
    bounds = dict(staff_member_id__in={pk for pk, day in windows}, start__lt=end, end__gt=start)
    busy = defaultdict(list)
    appointments = defaultdict(list)
    for appt in Appointment.objects.filter(**bounds).exclude(status__in=_NON_BLOCKING).order_by():
        busy[appt.staff_member_id].append((appt.start, appt.end))
        appointments[appt.staff_member_id].append(appt)
    for pk, begin, finish in Break.objects.filter(**bounds).order_by().values_list("staff_member_id", "start", "end"):
        busy[pk].append((begin, finish))
    prices = {}
    value, minutes = Decimal("0"), 0
    services = {s.pk: s for s in Service.objects.filter(category__salon=salon).order_by()}
    for service_id, level, amount in ServicePrice.objects.filter(
            active=True, service_id__in=services).order_by().values_list("service_id", "staff_level_id", "amount"):
        prices[service_id, level] = amount
        service = services[service_id]
        if service.active and service.total_minutes:
            value += amount
            minutes += service.total_minutes
    fallback = value / minutes if minutes else None
    by_id = {m.pk: m for m in members}
    result = {}
    for (pk, day), spans in windows.items():
        member = by_id[pk]
        free = _subtract(spans, _merge(busy[pk]))
        day_start = datetime.combine(day, time.min, tz)
        day_end = day_start + timedelta(days=1)
        value, minutes = Decimal("0"), 0
        for appt in appointments[pk]:
            if appt.end <= day_start or appt.start >= day_end:
                continue
            duration = (appt.end - appt.start) // timedelta(minutes=1)
            price = appt.price_override
            if price is None:
                price = prices.get((appt.service_id, member.staff_level_id))
            if price is not None and duration > 0:
                value += price
                minutes += duration
        rate = value / minutes if minutes else fallback
        result[pk, day] = []
        for begin, finish in free:
            length = (finish - begin) // timedelta(minutes=1)
            if length > 0 and length >= threshold_minutes:
                estimate = (rate * length).quantize(_CENT) if rate is not None else None
                result[pk, day].append(Gap(member, begin, finish, estimate))
    return result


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
    return gaps_for_days(salon, [staff_member], [day], threshold_minutes).get(
        (staff_member.pk, day), []
    )


def detect_gaps(staff_member, day, threshold_minutes=DEFAULT_THRESHOLD_MINUTES):
    """Alias for :func:`find_gaps`."""
    return find_gaps(staff_member, day, threshold_minutes)
