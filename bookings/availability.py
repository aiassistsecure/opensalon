"""Availability query: rostered time minus booked appointments.

Pure service module — no views, no UI. Appointments and online
booking may only offer rostered time, so availability starts from
``RosterPattern`` windows for the weekday and subtracts the day's
non-cancelled ``Appointment``s. Breaks are subtracted alongside
the appointments. This module is the single implementation both
doors (desk bookings and online booking) share.

Processing windows (PT-2): a service's process phase does NOT
block the stylist — while one guest's colour processes, the
stylist can work on another guest. An existing appointment
therefore blocks only its non-process segments (apply +
``service_minutes`` hands-on time, then finishing); the process
segment — starting after apply + ``service_minutes`` from the
appointment start and lasting the effective ``processing_minutes``
— is left free. A service with ``processing_minutes == 0`` blocks
its full stored span, exactly as before PT-2.

Phase resolution: durations are the EFFECTIVE (per-level
resolved) ones wherever the data supports it — when the
appointment's staff member has a ``staff_level`` and a
``ServicePrice`` row exists for (service, that level), its
``effective_*`` values speak; otherwise the ``Service`` defaults
speak. Appointments with no service on file block their full
stored span (their phases are unknowable). The same resolution
applies to a candidate service, resolved per staff member
against that member's level.

Resources (RES-2): when a candidate service requires resources
(RES-1 ``ServiceResourceRequirement`` rows, via
``Service.required_resources()`` — active resources only), a
placement is offered only while enough of each required resource
is free. Resources are salon-wide, not per-stylist: every
non-cancelled appointment that day whose service requires the
same resource consumes ``quantity`` of it. A resource is held
for an appointment's FULL stored span — a guest occupies the
chair/room while colour processes, even though the stylist is
free (PT-2) — so resource saturation is computed over full
spans, distinct from the stylist blocking segments above. A
placement is blocked when, at any moment of its full span,
existing consumption plus the candidate's ``quantity`` would
exceed the resource's ``capacity``. Services with no
requirements are never resource-blocked, and with no candidate
service there is nothing to resource-check.

Timezone: roster times are wall-clock times in the salon's timezone
(``Salon.timezone``); appointment datetimes are aware and compare
directly against the aware roster windows built here.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bookings.models import Appointment, Break
from saloncore.models import ServicePrice, ServiceResourceRequirement
from team.capabilities import performer_ids
from team.models import RosterPattern, ShiftOverride, StaffMember


@dataclass(frozen=True)
class FreeInterval:
    start: datetime
    end: datetime

    @property
    def minutes(self):
        return (self.end - self.start) // timedelta(minutes=1)


@dataclass(frozen=True)
class StaffAvailability:
    staff_member: StaffMember
    online_bookable: bool
    intervals: tuple

    @property
    def staff_member_id(self):
        return self.staff_member.pk


def _tz(salon):
    try:
        return ZoneInfo(salon.timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _merge(intervals):
    """Merge overlapping/touching [start, end) pairs, dropping empties."""
    ordered = sorted((s, e) for s, e in intervals if e > s)
    merged = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _phase_durations(service, price):
    """(apply, hands-on, process, finish) minutes for ``service``.

    ``price`` is the ``ServicePrice`` for one staff level or None;
    when given, its ``effective_*`` resolution speaks, otherwise
    the service defaults do. ``service_minutes`` (hands-on time in
    no named phase) has no per-level override and always comes
    from the service.
    """
    if price is not None:
        return (
            price.effective_apply_minutes,
            service.service_minutes,
            price.effective_processing_minutes,
            price.effective_finishing_minutes,
        )
    return (
        service.apply_minutes,
        service.service_minutes,
        service.processing_minutes,
        service.finishing_minutes,
    )


def blocking_segments(start, apply_m, hands_m, process_m, finish_m):
    """The [start, end) spans of one appointment that block a stylist.

    Two blocking runs — apply + hands-on, then finishing — with
    the process segment between them left unblocked. Zero-length
    runs are dropped; when ``process_m`` is 0 the runs touch and
    merge into the full span.
    """
    segments = []
    head = apply_m + hands_m
    if head:
        segments.append((start, start + timedelta(minutes=head)))
    if finish_m:
        finish_start = start + timedelta(minutes=head + process_m)
        segments.append((finish_start, finish_start + timedelta(minutes=finish_m)))
    return segments


def appointment_phases(appt, price=None):
    """Yield (service id, phase, start, end, nominal minutes) inside the stored visit.

    Processing releases the stylist but still holds the service's resources.
    A desk resize trims the tail or adds occupied time to the final service.
    """
    extras = appt.additional_services or []
    primary = extras[0].get("primary_phases") if extras else None
    if primary is None:
        primary = _phase_durations(appt.service, price) if appt.service_id else ()
    lines = [(appt.service_id, primary)]
    lines.extend((row["service_id"], row["phases"]) for row in extras)
    cursor = appt.start
    for service_id, durations in lines:
        for phase, minutes in zip(("apply", "hands-on", "process", "finish"), durations):
            if cursor >= appt.end:
                return
            if minutes:
                stop = min(appt.end, cursor + timedelta(minutes=minutes))
                yield service_id, phase, cursor, stop, minutes
                cursor = stop
    if cursor < appt.end:
        yield lines[-1][0], "hands-on", cursor, appt.end, (appt.end - cursor) // timedelta(minutes=1)


def appointment_blocking_segments(appt, price=None):
    return [(start, end) for _, phase, start, end, _ in appointment_phases(appt, price)
            if phase != "process"]


def _placement_intervals(windows, busy, durations):
    """FreeInterval spans in which a candidate service can start.

    A candidate starting at ``s`` fits when its whole span lies
    inside one roster window and neither of its blocking runs
    (see :func:`blocking_segments`) overlaps a busy span — its
    process segment may overlap busy time and other appointments'
    process segments freely. The returned intervals encode the
    feasible starts: a start ``s`` is feasible iff some returned
    interval has ``interval.start <= s`` and
    ``s + total <= interval.end``, which is exactly the check the
    online-booking slot path performs. With processing 0 the
    candidate's blocking runs are contiguous, so the result is
    precisely the blocking-free intervals at least ``total`` long
    — the pre-PT-2 behaviour.
    """
    apply_m, hands_m, process_m, finish_m = durations
    total = apply_m + hands_m + process_m + finish_m
    if total <= 0:
        return []
    total_td = timedelta(minutes=total)
    runs = []
    head = apply_m + hands_m
    if head:
        runs.append((0, head))
    if finish_m:
        runs.append((head + process_m, finish_m))
    placements = []
    for w_start, w_end in windows:
        lo, hi = w_start, w_end - total_td
        if hi < lo:
            continue
        ranges = [(lo, hi)]  # feasible start ranges, ends inclusive
        for b_start, b_end in busy:
            for offset, length in runs:
                # The run [s+offset, s+offset+length) overlaps
                # [b_start, b_end) iff s lies in the OPEN interval
                # (b_start-offset-length, b_end-offset); feasible
                # starts keep s <= its low end or s >= its high end.
                f_lo = b_start - timedelta(minutes=offset + length)
                f_hi = b_end - timedelta(minutes=offset)
                kept = []
                for r_lo, r_hi in ranges:
                    if r_lo <= f_lo:
                        kept.append((r_lo, min(r_hi, f_lo)))
                    if r_hi >= f_hi:
                        kept.append((max(r_lo, f_hi), r_hi))
                ranges = [(a, b) for a, b in kept if a <= b]
                if not ranges:
                    break
            if not ranges:
                break
        placements.extend((r_lo, r_hi + total_td) for r_lo, r_hi in ranges)
    return [FreeInterval(start=s, end=e) for s, e in sorted(placements)]


def _subtract(free, busy):
    """Return merged ``free`` intervals with merged ``busy`` removed."""
    result = list(free)
    for b_start, b_end in busy:
        remaining = []
        for start, end in result:
            if b_end <= start or b_start >= end:
                remaining.append((start, end))
                continue
            if b_start > start:
                remaining.append((start, b_start))
            if b_end < end:
                remaining.append((b_end, end))
        result = [(s, e) for s, e in remaining if e > s]
        if not result:
            break
    return result


def _saturated_spans(consumption, threshold):
    """Spans where summed consumption reaches ``threshold``.

    ``consumption`` is a list of (start, end, quantity) full-span
    usages of one resource. Sweep-line over the half-open spans.
    """
    events = []
    for start, end, qty in consumption:
        if end > start and qty:
            events.append((start, qty))
            events.append((end, -qty))
    events.sort(key=lambda e: e[0])
    spans = []
    level = 0
    span_start = None
    i = 0
    while i < len(events):
        moment = events[i][0]
        delta = 0
        while i < len(events) and events[i][0] == moment:
            delta += events[i][1]
            i += 1
        level += delta
        if level >= threshold and span_start is None:
            span_start = moment
        elif level < threshold and span_start is not None:
            spans.append((span_start, moment))
            span_start = None
    return spans


def _resource_forbidden_starts(salon, day_start, day_end, service):
    """Saturated spans per required resource for ``service``.

    Returns ``{resource_id: [(start, end), ...]}`` of full-span
    periods where existing consumption leaves less than the
    candidate's required quantity free, or None when the service
    requires no (active) resources.
    """
    requirements = list(service.required_resources())
    if not requirements:
        return None
    resource_ids = [r.resource_id for r in requirements]
    # How much of each required resource every other service uses.
    usage = {}
    for row in ServiceResourceRequirement.objects.filter(
        resource_id__in=resource_ids,
    ):
        usage[(row.service_id, row.resource_id)] = row.quantity
    consumption = {rid: [] for rid in resource_ids}
    members = StaffMember.objects.filter(salon=salon).values_list("pk", flat=True)
    day_appts = list(Appointment.objects.filter(
        staff_member_id__in=list(members), start__lt=day_end, end__gt=day_start,
    ).exclude(status=Appointment.Status.CANCELLED))
    stacked = [appt for appt in day_appts if appt.additional_services]
    prices = {}
    if stacked:
        from django.db.models import prefetch_related_objects
        prefetch_related_objects(stacked, "service", "staff_member")
        prices = {(p.service_id, p.staff_level_id): p for p in ServicePrice.objects.filter(
            service_id__in={a.service_id for a in stacked},
            staff_level_id__in={a.staff_member.staff_level_id for a in stacked},
        ).select_related("service")}
    for appt in day_appts:
        spans = [(appt.service_id, appt.start, appt.end)]
        if appt.additional_services:
            price = prices.get((appt.service_id, appt.staff_member.staff_level_id))
            spans = [(sid, start, end) for sid, _, start, end, _ in appointment_phases(appt, price)]
        for sid, start, end in spans:
            for rid in resource_ids:
                qty = usage.get((sid, rid))
                if qty:
                    consumption[rid].append((start, end, qty))
    saturated = {}
    for req in requirements:
        rid = req.resource_id
        threshold = req.resource.capacity - req.quantity + 1
        if threshold <= 0:
            # The candidate alone meets/exceeds capacity: the whole
            # day is saturated for this resource.
            saturated[rid] = [(day_start, day_end)]
        else:
            saturated[rid] = _saturated_spans(consumption[rid], threshold)
    return saturated


def _apply_resource_filter(intervals, saturated, durations):
    """Drop placements whose full span hits a saturated span."""
    total = sum(durations)
    if total <= 0:
        return intervals
    total_td = timedelta(minutes=total)
    forbidden = []
    for spans in saturated.values():
        for s_start, s_end in spans:
            forbidden.append((s_start - total_td, s_end))
    kept_intervals = []
    for interval in intervals:
        lo, hi = interval.start, interval.end - total_td
        if hi < lo:
            continue
        ranges = [(lo, hi)]
        for f_lo, f_hi in forbidden:
            kept = []
            for r_lo, r_hi in ranges:
                if r_lo <= f_lo:
                    kept.append((r_lo, min(r_hi, f_lo)))
                if r_hi >= f_hi:
                    kept.append((max(r_lo, f_hi), r_hi))
            ranges = [(a, b) for a, b in kept if a <= b]
            if not ranges:
                break
        kept_intervals.extend(
            FreeInterval(start=a, end=b + total_td) for a, b in ranges
        )
    return tuple(sorted(kept_intervals, key=lambda i: i.start))


def available_slots(salon, day, service=None, *, online_only=False):
    """Free intervals per staff member for ``salon`` on ``day``.

    Args:
        salon: ``saloncore.Salon`` instance.
        day: a ``datetime.date`` (a datetime is reduced to its date
            in the salon timezone).
        service: optional ``saloncore.Service``; when given, the
            intervals are placement intervals for that service
            (see :func:`_placement_intervals`): only placements
            whose blocking segments fit are returned. With no
            processing involved this is the historical rule —
            intervals at least ``service.total_minutes`` long.
            When omitted, the plain blocking-free intervals are
            returned (roster minus blocking segments and breaks).
        online_only: when True, staff with ``online_bookable=False``
            are excluded entirely; when False (default) they are
            included with ``online_bookable`` flagged False on their
            result, so in-salon booking can still use them.

    Returns:
        list of ``StaffAvailability`` for active staff of the salon
        who have at least one active roster window that weekday
        (possibly with no free intervals left), ordered by staff
        display name (StaffMember's default ordering).
    """
    tz = _tz(salon)
    if isinstance(day, datetime):
        day = day.astimezone(tz).date() if day.tzinfo else day.date()
    day_start = datetime.combine(day, time.min, tzinfo=tz)
    day_end = day_start + timedelta(days=1)

    staff_qs = StaffMember.objects.filter(salon=salon, active=True)
    if online_only:
        staff_qs = staff_qs.filter(online_bookable=True)
    staff = list(staff_qs)
    if service is not None:
        # Capability: a service only offers the staff who perform
        # it (team.capabilities). An open service (no rows, no
        # prices) restricts nobody.
        ids = performer_ids(salon, service)
        if ids is not None:
            staff = [member for member in staff if member.pk in ids]

    overrides = {
        o.staff_member_id: o
        for o in ShiftOverride.objects.filter(staff_member__in=staff, date=day)
    }
    patterns = RosterPattern.objects.filter(
        staff_member__in=staff, weekday=day.weekday(), active=True,
    ).select_related("staff_member")
    windows = {}
    for pattern in patterns:
        if pattern.staff_member_id in overrides:
            continue  # the instance rules this date, not the pattern
        windows.setdefault(pattern.staff_member_id, []).append((
            datetime.combine(day, pattern.start_time, tzinfo=tz),
            datetime.combine(day, pattern.end_time, tzinfo=tz),
        ))
    for member_id, override in overrides.items():
        if not override.is_off:
            windows.setdefault(member_id, []).append((
                datetime.combine(day, override.start_time, tzinfo=tz),
                datetime.combine(day, override.end_time, tzinfo=tz),
            ))
    if not windows:
        return []

    appointments = Appointment.objects.filter(
        staff_member_id__in=windows.keys(),
        start__lt=day_end, end__gt=day_start,
    ).exclude(status=Appointment.Status.CANCELLED).select_related(
        "service", "staff_member",
    )
    # Per-level phase resolution (module docstring): one query for
    # every (service, level) pair this day can need — the existing
    # appointments' pairs plus the candidate service at each
    # member's level.
    level_ids = {m.staff_level_id for m in staff if m.staff_level_id}
    level_ids |= {a.staff_member.staff_level_id for a in appointments
                  if a.staff_member.staff_level_id}
    service_ids = {a.service_id for a in appointments if a.service_id}
    if service is not None:
        service_ids.add(service.pk)
    prices = {}
    if level_ids and service_ids:
        for price in ServicePrice.objects.filter(
            service_id__in=service_ids, staff_level_id__in=level_ids,
        ).select_related("service"):
            prices[(price.service_id, price.staff_level_id)] = price

    def _price_for(service_id, level_id):
        if service_id is None or level_id is None:
            return None
        return prices.get((service_id, level_id))

    busy = {}
    for appt in appointments:
        price = _price_for(appt.service_id, appt.staff_member.staff_level_id)
        busy.setdefault(appt.staff_member_id, []).extend(
            appointment_blocking_segments(appt, price)
        )
    # Breaks are busy time too: no client, no service, but the
    # span is not bookable — paid or unpaid makes no difference
    # to the math.
    for br in Break.objects.filter(
        staff_member_id__in=windows.keys(),
        start__lt=day_end, end__gt=day_start,
    ):
        busy.setdefault(br.staff_member_id, []).append((br.start, br.end))

    # RES-2: salon-wide resource saturation for the candidate
    # service (None when it requires no active resources).
    saturated = None
    if service is not None:
        saturated = _resource_forbidden_starts(
            salon, day_start, day_end, service)

    results = []
    for member in staff:
        if member.pk not in windows:
            continue
        member_windows = _merge(windows[member.pk])
        member_busy = _merge(busy.get(member.pk, []))
        if service is None:
            free = _subtract(member_windows, member_busy)
            intervals = tuple(FreeInterval(start=s, end=e) for s, e in free)
        else:
            price = _price_for(service.pk, member.staff_level_id)
            durations = _phase_durations(service, price)
            intervals = tuple(_placement_intervals(
                member_windows, member_busy, durations,
            ))
            if saturated is not None:
                intervals = _apply_resource_filter(
                    intervals, saturated, durations)
        results.append(StaffAvailability(
            staff_member=member,
            online_bookable=member.online_bookable,
            intervals=intervals,
        ))
    return results
