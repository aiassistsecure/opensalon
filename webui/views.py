"""Server-rendered pages for the salon floor.

Every page reads real rows through the existing apps' models. The
day book consumes the bookings lane's feed
(:mod:`bookings.daybook`) — the view-context contract that lane
publishes for this track — and enriches it with presentation math
(position, overlap lanes, utilization, prices) here, so the feed
itself stays UI-free.

Prices: the Appointment record carries no price of its own in the
current model, so a block's price is the price-book price for that
service at that stylist's level — the same rule the price book page
renders by. When no row exists at the stylist's own level (imported
books can carry split level identities), the price falls back to
the service's Base (menu) row — a real price for that service,
never an invented one. A service with no price-book row at all
renders no price; nothing is invented. Projected revenue is the sum
of those resolved prices over the day's records, and the count of
unpriced records travels with it so the figure is never mistaken
for complete when it is not.
"""

import calendar
import datetime
from types import SimpleNamespace
import json
import os
from decimal import Decimal, InvalidOperation
from threading import Lock
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, connection, transaction
from django.db.models import Count, Max, Min, Q
from django.http import HttpResponseNotFound, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.http import require_POST

from bookings.availability import _phase_durations, _tz, appointment_phases
from bookings.daybook import appointment_service_label
from bookings.daybook import blocks_for_day as feed_blocks_for_day
from bookings.daybook import (
    day_appointments, load_day_appointments, sale_state_from, sale_states_for_day,
)
from bookings.gaps import gaps_for_days
from bookings.models import (
    Appointment, AppointmentNote, Break, TurnEntry, WaitlistEntry,
)
from bookings.turns import (
    call_next,
    convert_to_appointment,
    eligible_staff,
    next_up,
    taken_map,
    waiting_queue,
)
from clients.models import Client, ClientNote
from saloncore.models import Salon, Service, ServiceCategory, ServicePrice, StaffLevel
from webui.models import SyncStatus
from team.models import (
    AttendanceRecord,
    RosterPattern,
    StaffMember,
    StaffNotification,
    ShiftOverride,
)
from team.roster_week import roster_week as build_roster_week

# The day book window: 8:00 to 20:00 salon-local.
DAY_START_HOUR = 8
DAY_END_HOUR = 20

_STATUS_LABELS = dict(Appointment.Status.choices)

# The desk's status flow, in order. Each entry: the status it
# sets, the button label, and whether it is the primary action.
# The rail renders these for the selected appointment; the status
# endpoint accepts exactly these transitions.
_STATUS_ACTIONS = {
    Appointment.Status.BOOKED: [
        (Appointment.Status.ARRIVED, "Check In", True),
        (Appointment.Status.NO_SHOW, "No-show", False),
        (Appointment.Status.CANCELLED, "Cancel", False),
    ],
    Appointment.Status.CONFIRMED: [
        (Appointment.Status.ARRIVED, "Check In", True),
        (Appointment.Status.NO_SHOW, "No-show", False),
        (Appointment.Status.CANCELLED, "Cancel", False),
    ],
    Appointment.Status.ARRIVED: [
        (Appointment.Status.IN_SERVICE, "Start Service", True),
        (Appointment.Status.BOOKED, "Undo Check In", False),
        (Appointment.Status.CANCELLED, "Cancel", False),
    ],
    Appointment.Status.IN_SERVICE: [
        (Appointment.Status.COMPLETED, "Complete", True),
    ],
    Appointment.Status.NO_SHOW: [
        (Appointment.Status.BOOKED, "Undo No-show", True),
    ],
}


def _status_toggles(status):
    """Check-in and no-show as full toggles, not one-way trips.

    Each toggle carries its current state and the target a flip
    posts; the transition table above governs legality, so a
    toggle is just the honest switch for moves the table already
    allows both ways. A toggle the appointment has outgrown —
    checked in, then the service started — still shows its
    state, disabled: history is not rewritten by flipping a
    switch.
    """
    S = Appointment.Status
    pre_arrival = status in (S.BOOKED, S.CONFIRMED)
    return [
        {
            "key": "checkin",
            "label": "Checked in",
            "on": status in (S.ARRIVED, S.IN_SERVICE, S.COMPLETED),
            "enabled": pre_arrival or status == S.ARRIVED,
            "target": S.BOOKED if status == S.ARRIVED else S.ARRIVED,
        },
        {
            "key": "noshow",
            "label": "No-show",
            "on": status == S.NO_SHOW,
            "enabled": pre_arrival or status == S.NO_SHOW,
            "target": S.BOOKED if status == S.NO_SHOW else S.NO_SHOW,
        },
    ]


# Targets the toggles own; the button row keeps the rest.
_TOGGLE_TARGETS = {
    Appointment.Status.ARRIVED,
    Appointment.Status.NO_SHOW,
    Appointment.Status.BOOKED,
}

# A follow-on service starting within this gap of the previous one's
# end belongs to the same visit (the detail rail's Service Stack).
VISIT_GAP = datetime.timedelta(minutes=15)
# Who cannot be offered as a checkout line. COMPLETED is
# deliberately absent (Mark, 2026-12-01): completing a service
# is the stylist's signal that the guest is ready — she walks
# to the counter and the desk settles her. A completed service
# stays checkout-eligible until a completed SALE bills it;
# the sale, not the service status, is what closes the visit
# (the double-billing guards in _do_checkout key off sales).
CHECKOUT_INELIGIBLE_STATUSES = (
    Appointment.Status.CANCELLED, Appointment.Status.NO_SHOW,
)
# A receipt uses several writes on embedded NEDB. Serialize till requests
# in the serving process so two desks cannot simultaneously sell one visit.
_checkout_lock = Lock()


def _appointment_chains(ordered_appointments):
    visit, visit_end = [], None
    for appointment in ordered_appointments:
        if visit and appointment.start > visit_end + VISIT_GAP:
            yield visit
            visit, visit_end = [], None
        visit.append(appointment)
        visit_end = max(visit_end or appointment.end, appointment.end)
    if visit:
        yield visit

# An in-span gap at least this long counts as an opening.
OPENING_MIN_MINUTES = 30


def _assign_lanes(blocks):
    """Overlap lanes for one column's blocks (in start order).

    Chained overlaps form a cluster; inside a cluster each block
    takes the first lane free at its start. Sets ``lane``/``lanes``
    (and the derived ``left``/``width`` percentages) on each block
    dict, so back-to-back services render side by side at their true
    times instead of stacking — no time is ever shifted.
    """
    clusters, current, current_end = [], [], None
    for block in blocks:
        if current and block["_start"] >= current_end:
            clusters.append(current)
            current, current_end = [], None
        current.append(block)
        current_end = max(current_end or block["_end"], block["_end"])
    if current:
        clusters.append(current)
    for cluster in clusters:
        lane_ends = []
        for block in cluster:
            for lane, end in enumerate(lane_ends):
                if block["_start"] >= end:
                    lane_ends[lane] = block["_end"]
                    block["lane"] = lane
                    break
            else:
                lane_ends.append(block["_end"])
                block["lane"] = len(lane_ends) - 1
        width = 100.0 / len(lane_ends)
        for block in cluster:
            block["lanes"] = len(lane_ends)
            block["left"] = round(block["lane"] * width, 2)
            block["width"] = round(width, 2)
            # How many blocks are live at the busiest instant of this
            # block's own span — its personal crowding, which (with its
            # duration) drives both the degradation flags below and
            # the column's width ask: a crowded column widens instead
            # of squeezing its blocks unreadable.
            probes = {block["_start"]}
            probes.update(
                b["_start"]
                for b in cluster
                if block["_start"] < b["_start"] < block["_end"]
            )
            block["overlap"] = max(
                sum(1 for b in cluster if b["_start"] <= t < b["_end"])
                for t in probes
            )
            duration = block["_end"] - block["_start"]
            # Degradation order as a block narrows: the service line
            # yields first (mini); the price goes only when the block
            # is too short to hold its rows at all (micro). A block
            # keeps its service unless it is brief, or crowded AND
            # brief — a long appointment keeps its name even inside a
            # three-lane cluster.
            block["mini"] = duration < datetime.timedelta(minutes=45) or (
                block["overlap"] >= 3
                and duration < datetime.timedelta(minutes=90)
            )
            block["micro"] = duration < datetime.timedelta(minutes=30)


def _phase_segments(appt, price, start, end):
    """Phase segments of one day-book block (PT-3), in order.

    Durations come from :func:`bookings.availability._phase_durations`
    — the PT-2 resolution (the ``ServicePrice`` for the stylist's
    level speaks through its ``effective_*`` values, else the
    service defaults) — so the picture can never disagree with
    availability about where the process window sits. Each segment
    carries its position as a percentage OF THE BLOCK (``top`` /
    ``height``), ready for the template to paint inside it.

    Returns [] when there is nothing distinct to show: no service
    on file, or an effective processing time of 0 — those blocks
    render exactly as they did before PT-3.
    """
    if appt is None or end <= start:
        return []
    phases = list(appointment_phases(appt, price))
    if not any(name == "process" for _, name, *_ in phases):
        return []
    labels = {"apply": "Application", "hands-on": "Hands-on", "process": "Processing", "finish": "Finishing"}
    segments = []
    for _, name, begin, stop, scheduled in phases:
        offset = (begin - start).total_seconds() / 60
        minutes = (stop - begin).total_seconds() / 60
        segments.append({
            "name": name, "label": labels[name], "minutes": int(minutes),
            "offset_minutes": offset, "scheduled_minutes": scheduled, "is_process": name == "process",
            "top": round(100 * (begin - start) / (end - start), 2),
            "height": round(100 * (stop - begin) / (end - start), 2),
            "time_label": f"{_fmt_time(begin.astimezone(start.tzinfo).time())} – "
                          f"{_fmt_time(stop.astimezone(start.tzinfo).time())}",
        })
    return segments


def _union_minutes(intervals):
    """Total minutes covered by a set of (start, end) datetimes."""
    total, covered_until = 0.0, None
    for start, end in sorted(intervals):
        if covered_until is None or start > covered_until:
            total += (end - start).total_seconds() / 60
            covered_until = end
        elif end > covered_until:
            total += (end - covered_until).total_seconds() / 60
            covered_until = end
    return total


def _gap_count(intervals, span_start, span_end):
    """Count uncovered gaps >= OPENING_MIN_MINUTES inside a span."""
    gaps, covered_until = 0, span_start
    for start, end in sorted(intervals):
        if start > covered_until:
            if (start - covered_until).total_seconds() / 60 >= OPENING_MIN_MINUTES:
                gaps += 1
        covered_until = max(covered_until, end)
    if (span_end - covered_until).total_seconds() / 60 >= OPENING_MIN_MINUTES:
        gaps += 1
    return gaps


def _pct(moment, day_start, day_end):
    """Position of a time as a % of the day window (for CSS top/height)."""
    span = (day_end - day_start).total_seconds()
    return round((moment - day_start).total_seconds() / span * 100, 2)


def _fmt_time(t):
    # Portable 12-hour label ("9 AM", "9:30 AM", "12 PM"). Built
    # with an f-string because the "%-I" strftime flag is glibc-only
    # and raises ValueError on Windows — the pilot install's first
    # page load found it (2026-10-31). Never use "%-" flags here.
    hour = t.hour % 12 or 12
    suffix = "AM" if t.hour < 12 else "PM"
    if t.minute:
        return f"{hour}:{t.minute:02d} {suffix}"
    return f"{hour} {suffix}"


def _fmt_date_label(d, with_year=False):
    # "Sat, Oct 3" (+ ", 2026" with_year). "%-d" is glibc-only too;
    # same Windows lesson as _fmt_time.
    label = f"{d.strftime('%a, %b')} {d.day}"
    return f"{label}, {d.year}" if with_year else label


def _initials(name):
    parts = [p for p in name.split() if p]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def _price_label(amount):
    """Book price label: whole dollars stay whole; None stays blank."""
    if amount is None:
        return ""
    if amount == amount.to_integral_value():
        return f"${amount:.0f}"
    return f"${amount:.2f}"


def _money_label(amount):
    return f"${amount:,.0f}" if amount == amount.to_integral_value() else f"${amount:,.2f}"


def _duration_label(minutes):
    hours, mins = divmod(int(minutes), 60)
    if hours and mins:
        return f"{hours}h {mins}m"
    return f"{hours}h" if hours else f"{mins}m"


def _gaps_strip(salon, members, today, tz):
    """Today's and tomorrow's bookable holes, from GB-1's service.

    Every fact comes from :func:`bookings.gaps.find_gaps` over the
    salon's real roster/appointment rows — nothing is computed or
    invented here beyond presentation labels. Days are anchored to
    the salon's today (not the viewed day): the strip answers "what
    can we still sell next", wherever the desk is browsing.
    """
    days = []
    total_count = 0
    total_value = Decimal("0")
    gaps = gaps_for_days(salon, members, [today, today + datetime.timedelta(days=1)])
    for offset, label in ((0, "Today"), (1, "Tomorrow")):
        day = today + datetime.timedelta(days=offset)
        rows = []
        for member in members:
            for gap in gaps.get((member.pk, day), ()):
                rows.append({
                    "staff_name": member.display_name,
                    "start": gap.start,
                    "time_label": (
                        f"{_fmt_time(gap.start.astimezone(tz).time())} – "
                        f"{_fmt_time(gap.end.astimezone(tz).time())}"
                    ),
                    "duration_minutes": gap.duration_minutes,
                    "duration_label": _duration_label(gap.duration_minutes),
                    "estimated_value": gap.estimated_value,
                    "value_label": _price_label(gap.estimated_value),
                })
                total_count += 1
                if gap.estimated_value is not None:
                    total_value += gap.estimated_value
        rows.sort(key=lambda r: (r["start"], r["staff_name"]))
        day_value = sum(
            (r["estimated_value"] for r in rows
             if r["estimated_value"] is not None), Decimal("0"))
        days.append({
            "date": day, "label": label,
            "date_label": _fmt_date_label(day),
            "rows": rows, "count": len(rows),
            "total_label": _price_label(day_value) if rows else "",
        })
    return {
        "days": days,
        "has_gaps": total_count > 0,
        "total_count": total_count,
        "total_value_label": _price_label(total_value) if total_count else "",
    }


def _day_navigation(day):
    def month(offset):
        year, index = divmod(day.year * 12 + day.month - 1 + offset, 12)
        number = index + 1
        return datetime.date(year, number, min(day.day, calendar.monthrange(year, number)[1]))

    return (
        ("Day", day - datetime.timedelta(days=1), day + datetime.timedelta(days=1)),
        ("Week", day - datetime.timedelta(weeks=1), day + datetime.timedelta(weeks=1)),
        ("Month", month(-1), month(1)),
    )


def _day_book_context(request, *, light=False, kit=None):
    """Build one day's book.

    ``kit`` lets a caller that already holds shared facts hand
    them down (members, prices, the day's rows, client
    aggregates) instead of every day re-scanning for them — on
    a scan-priced store each avoided pass is real time. ``light``
    skips detail rail reads for the day pack, which carries blocks
    and summary facts.
    """
    kit = kit or {}
    salon = kit.get("salon") or Salon.objects.order_by("id").first()
    tz = _tz(salon) if salon is not None else timezone.get_current_timezone()
    # "Today" is the salon's today. The server clock (UTC) rolls into
    # tomorrow while the salon is still in its evening; a book that
    # opens on the wrong day — and never draws its now-line — is
    # worse than useless at the front desk.
    today = timezone.now().astimezone(tz).date()
    try:
        day = datetime.date.fromisoformat(request.GET.get("date", ""))
    except ValueError:
        day = today
    weekday = day.weekday()  # Monday = 0; RosterPattern.Weekday matches.
    day_start = datetime.datetime.combine(day, datetime.time(DAY_START_HOUR), tzinfo=tz)
    day_end = datetime.datetime.combine(day, datetime.time(DAY_END_HOUR), tzinfo=tz)
    hours = [
        {
            "label": _fmt_time(datetime.time(h)),
            "top": _pct(
                datetime.datetime.combine(day, datetime.time(h), tzinfo=tz),
                day_start,
                day_end,
            ),
        }
        for h in range(DAY_START_HOUR, DAY_END_HOUR + 1)
    ]
    monday = day - datetime.timedelta(days=weekday)
    week_days = [monday + datetime.timedelta(days=i) for i in range(7)]

    cat_filter = request.GET.get("cat", "")
    status_filter = request.GET.get("status", "")

    staff = []
    checkout_staff = []
    rail_payloads = {}
    member_spans = {}
    agenda_pool = []
    default_rail = None
    kpi = {"avg_ticket_label": "—", "new_clients": 0}
    intel = {
        "next_label": "No 45+ min opening",
        "next_sub": "",
        "top_label": "—",
        "completed": 0,
        "remaining": 0,
    }
    agenda = []
    agenda_now_index = None
    overview = {
        "appointments": 0,
        "visits": 0,
        "revenue": Decimal("0"),
        "revenue_label": "$0",
        "unpriced": 0,
        "utilization": None,
        "openings": 0,
    }
    defer_till = (settings.DAYBOOK_DEFER_TILL and not light
                  and request.GET.get("till") != "full")
    categories = []
    if salon is not None:
        categories = kit.get("categories") or list(
            ServiceCategory.objects.filter(salon=salon, active=True).order_by(
                "sort_order", "name"
            )
        )
        members = (
            kit["members"]
            if "members" in kit
            else list(
                StaffMember.objects.filter(salon=salon, active=True)
                .select_related("staff_level")
                .prefetch_related("roster_patterns")
            )
        )
        prices, base_level_id = (
            kit["prices"] if "prices" in kit else _price_lookup(salon)
        )
        if "day_appts" in kit:
            day_appts = kit["day_appts"]
        else:
            midnight = datetime.datetime.combine(day, datetime.time.min, tzinfo=tz)
            day_appts = load_day_appointments(day_appointments(
                members, midnight, midnight + datetime.timedelta(days=1)
            ))
        # The feed renders the SAME rows: hand them over instead
        # of letting it scan the appointments table a second time.
        feed = {
            c.staff_member_id: c
            for c in feed_blocks_for_day(
                salon, day, appointments=day_appts, members=members,
                include_sale_states=not defer_till,
            )
        }
        appt_by_id = {a.pk: a for a in day_appts}
        def amount_for(appt):
            return _amount_for(appt, prices, base_level_id)

        # ---- visits: same client + stylist, chained by VISIT_GAP ----
        visits = {}
        grouped = {}
        for appt in day_appts:
            grouped.setdefault((appt.client_id, appt.staff_member_id), []).append(appt)
        for group in grouped.values():
            for visit in _appointment_chains(group):
                for item in visit:
                    visits[item.pk] = visit

        # ---- per-client facts for the rail (record only) ----
        client_ids = {a.client_id for a in day_appts}
        # One aggregate pass over the day's clients, not three:
        # visit counts and first-visit days come from the same
        # grouped scan. First-visit days follow one rule shared
        # by the ribbon's new count and the blocks' new-guest
        # highlight: a client is new on the day of their
        # first-ever appointment.
        aggregates = (
            kit["aggregates"]
            if "aggregates" in kit
            else {
                row["client_id"]: row
                for row in Appointment.objects.filter(client_id__in=client_ids)
                .values("client_id")
                .annotate(n=Count("id"), first=Min("start"))
            }
        )
        first_days = {
            cid: row["first"].astimezone(tz).date()
            for cid, row in aggregates.items()
        }
        # Rail-only reads: the pack never renders a card.
        client_notes = {}
        appt_notes = {}
        checkout_candidates = {}
        if not light:
            from checkout.deposits import available_by_appointment

            if day_appts:
                checkout_staff = [
                    {"id": member.pk, "name": member.display_name} for member in members
                ]
            clients_by_day = {}
            for item in day_appts:
                if item.status not in CHECKOUT_INELIGIBLE_STATUSES:
                    key = item.client_id, item.start.astimezone(tz).date()
                    clients_by_day.setdefault(key, []).append(item)
            for appointments in clients_by_day.values():
                for chain in _appointment_chains(appointments):
                    for item in chain:
                        checkout_candidates[item.pk] = chain
            deposit_by_appt = available_by_appointment(day_appts)
            visit_counts = {cid: row["n"] for cid, row in aggregates.items()}
            for note in ClientNote.objects.filter(
                client_id__in=client_ids
            ).order_by("-created_at"):
                client_notes.setdefault(note.client_id, []).append(
                    {"id": note.pk, "body": note.body}
                )
            for note in AppointmentNote.objects.filter(
                appointment_id__in=appt_by_id
            ).order_by("-created_at"):
                appt_notes.setdefault(note.appointment_id, []).append(
                    {"id": note.pk, "body": note.body}
                )

        def rail_service_line(item, service_line):
            key, _, name, minutes, amount = service_line
            primary = key == str(item.pk)
            return {
                "id": item.pk if primary else key,
                "appointment_id": item.pk,
                "primary": primary,
                "service": name,
                "staff_id": item.staff_member_id,
                "staff_name": item.staff_member.display_name,
                "time_label": _fmt_time(item.start.astimezone(tz).time()),
                "duration_label": _duration_label(minutes),
                "price_label": _price_label(amount),
                "price": str(amount) if amount is not None else "",
                "price_overridden": primary and item.price_override is not None,
            }

        def rail_payload(appt, block):
            visit = visits[appt.pk]
            stack, stack_minutes, stack_total = [], 0, Decimal("0")
            for item in visit:
                for service_line in _priced_appointment_services(item, prices, base_level_id):
                    _, _, _, minutes, amount = service_line
                    stack_minutes += minutes
                    if amount is not None:
                        stack_total += amount
                    line = rail_service_line(item, service_line)
                    line["current"] = item.pk == appt.pk
                    stack.append(line)
            visit_ids = {item.pk for item in visit}
            additional_services = []
            for item in checkout_candidates.get(appt.pk, ()):
                if item.pk in visit_ids:
                    continue
                lines = list(_priced_appointment_services(item, prices, base_level_id))
                optional = rail_service_line(item, lines[0])
                optional["service"] = appointment_service_label(item)
                optional["price_label"] = _price_label(amount_for(item))
                optional["lines"] = [rail_service_line(item, line) for line in lines]
                additional_services.append(optional)
            client = appt.client
            visit_deposit = sum(
                (
                    deposit_by_appt.get(item.pk, Decimal("0"))
                    for item in visit
                ),
                Decimal("0"),
            )
            primary_amount = next(
                line["price"] for line in stack if line["current"] and line["primary"]
            )
            return {
                "id": appt.pk,
                "history_url": reverse("webui:daybook_history", args=[appt.pk]),
                "time_label": (
                    f"{_fmt_time(appt.start.astimezone(tz).time())} – "
                    f"{_fmt_time(appt.end.astimezone(tz).time())}"
                ),
                "date_label": _fmt_date_label(day, with_year=True),
                "status": appt.status,
                "status_label": _STATUS_LABELS.get(appt.status, appt.status),
                "actions": [
                    {"status": s, "label": label, "primary": primary}
                    for s, label, primary in _STATUS_ACTIONS.get(appt.status, [])
                    if s not in _TOGGLE_TARGETS
                ],
                "toggles": _status_toggles(appt.status),
                "client_name": client.display_name
                if hasattr(client, "display_name")
                else f"{client.first_name} {client.last_name}".strip(),
                "client_initials": _initials(
                    f"{client.first_name} {client.last_name}"
                ),
                "client_email": client.email,
                "client_phone": client.phone,
                "client_sms": client.sms_opt_in,
                "client_email_opt": client.email_opt_in,
                "client_visits": visit_counts.get(client.pk, 0),
                "stack": stack,
                "additional_services": additional_services,
                "stack_total_label": _duration_label(stack_minutes),
                "stack_price_label": _price_label(stack_total) if stack_total else "",
                "deposit_held": str(visit_deposit) if visit_deposit else "",
                "deposit_held_label": (
                    _price_label(visit_deposit) if visit_deposit else ""
                ),
                "deposit_due": (
                    str(appt.deposit_due_amount)
                    if appt.deposit_due_amount
                    else ""
                ),
                "deposit_due_label": (
                    _price_label(appt.deposit_due_amount)
                    if appt.deposit_due_amount
                    else ""
                ),
                "due_after_deposit_label": (
                    _price_label(max(stack_total - visit_deposit, Decimal("0")))
                    if stack_total
                    else ""
                ),
                "stylist_name": appt.staff_member.display_name,
                "stylist_initials": _initials(appt.staff_member.display_name),
                "stylist_level": appt.staff_member.staff_level.name
                if appt.staff_member.staff_level_id
                else "",
                "price_label": _price_label(Decimal(primary_amount)) if primary_amount else "",
                "price": primary_amount,
                "price_overridden": appt.price_override is not None,
                "salon_name": salon.name,
                "appt_notes": appt_notes.get(appt.pk, []),
                "client_notes": client_notes.get(client.pk, []),
                "patch_test_flag": block.patch_test_flag,
                "patch_test_label": block.patch_test_label,
            }

        # The roster book's instance layer: an override rules its
        # date in this book too (bands, minutes, openings follow).
        # The pack's kit carries the whole week's overrides and
        # breaks from two range queries; a lone day queries its
        # own, exactly as before.
        if "overrides" in kit:
            day_overrides = kit["overrides"].get(day, {})
        else:
            day_overrides = {
                o.staff_member_id: o
                for o in ShiftOverride.objects.filter(
                    staff_member__in=members, date=day
                )
            }
        block_index = 0
        # Phase resolution for block segments (PT-3): one pass for
        # every (service, level) price row the day can need, keyed
        # the way bookings.availability resolves them.
        phase_prices = {}
        _phase_services = {a.service_id for a in day_appts if a.service_id}
        _phase_levels = {
            m.staff_level_id for m in members if m.staff_level_id
        }
        if _phase_services and _phase_levels:
            for _p in ServicePrice.objects.filter(
                service_id__in=_phase_services,
                staff_level_id__in=_phase_levels,
            ).select_related("service"):
                phase_prices[(_p.service_id, _p.staff_level_id)] = _p
        # The day's breaks, grouped by stylist: drawn as their
        # own blocks and counted as busy time in the openings
        # math below — never as booked work.
        if "breaks_week" in kit:
            day_break_rows = [
                br
                for br in kit["breaks_week"]
                if br.start < day_end and br.end > day_start
            ]
        else:
            day_break_rows = Break.objects.filter(
                staff_member__in=members, start__lt=day_end, end__gt=day_start
            )
        day_breaks = {}
        for br in day_break_rows:
            day_breaks.setdefault(br.staff_member_id, []).append(br)
        total_booked, total_roster, total_openings = 0.0, 0.0, 0
        revenue, unpriced = Decimal("0"), 0
        for member in members:
            ov = day_overrides.get(member.pk)
            if ov is not None:
                patterns = [] if ov.is_off else [
                    SimpleNamespace(start_time=ov.start_time, end_time=ov.end_time)
                ]
            else:
                patterns = [
                    p for p in member.roster_patterns.all() if p.active and p.weekday == weekday
                ]
            bands = []
            roster_minutes = 0.0
            for p in patterns:
                band_start = datetime.datetime.combine(day, p.start_time, tzinfo=tz)
                band_end = datetime.datetime.combine(day, p.end_time, tzinfo=tz)
                roster_minutes += (band_end - band_start).total_seconds() / 60
                bands.append(
                    {
                        "top": _pct(band_start, day_start, day_end),
                        "height": _pct(band_end, day_start, day_end)
                        - _pct(band_start, day_start, day_end),
                        "label": f"{_fmt_time(p.start_time)} – {_fmt_time(p.end_time)}",
                        "_start": band_start,
                        "_end": band_end,
                    }
                )
            blocks = []
            column = feed.get(member.pk)
            for raw in column.blocks if column else ():
                start = raw.start.astimezone(tz)
                end = raw.end.astimezone(tz)
                appt = appt_by_id.get(raw.appointment_id)
                amount = amount_for(appt) if appt is not None else None
                if amount is None:
                    unpriced += 1
                else:
                    revenue += amount
                if not light and appt is not None:
                    rail_payloads[raw.appointment_id] = rail_payload(appt, raw)
                segments = _phase_segments(
                    appt,
                    phase_prices.get(
                        (appt.service_id, appt.staff_member.staff_level_id)
                    )
                    if appt is not None
                    else None,
                    start,
                    end,
                )
                process_seg = next(
                    (s for s in segments if s["is_process"]), None
                )
                blocks.append(
                    {
                        "appointment_id": raw.appointment_id,
                        "client_name": raw.client_display_name,
                        "client_initials": _initials(raw.client_display_name),
                        "service_name": raw.service_name,
                        "category_name": raw.service_category_name,
                        "cat_key": slugify(raw.service_category_name) or "misc",
                        "is_new": (
                            appt is not None
                            and first_days.get(appt.client_id) == day
                        ),
                        "status": raw.status,
                        "sale_state": raw.sale_state,
                        "patch_test_flag": raw.patch_test_flag,
                        "patch_test_reason": raw.patch_test_reason,
                        "status_label": _STATUS_LABELS.get(raw.status, raw.status),
                        "top": _pct(start, day_start, day_end),
                        "height": max(
                            _pct(end, day_start, day_end)
                            - _pct(start, day_start, day_end),
                            4.0,
                        ),
                        "time_label": f"{_fmt_time(start.time())} – {_fmt_time(end.time())}",
                        "resize_start_minutes": start.hour * 60 + start.minute,
                        "resize_end_minutes": (end.date() - start.date()).days * 1440 + end.hour * 60 + end.minute,
                        "resize_min_minutes": _resize_minimum(appt) if appt else 5,
                        "segments": segments,
                        "has_processing": process_seg is not None,
                        "process_label": (
                            f"Processing {process_seg['time_label']} · "
                            "stylist free"
                            if process_seg is not None
                            else ""
                        ),
                        "price_label": _price_label(amount),
                        "_amount": amount,
                        "_deposit_due": (
                            appt.deposit_due_amount
                            if appt is not None
                            else Decimal("0")
                        ),
                        "index": block_index,
                        "_start": start,
                        "_end": end,
                    }
                )
                block_index += 1
            clipped = [
                (max(b["_start"], day_start), min(b["_end"], day_end))
                for b in blocks
                if b["_end"] > day_start and b["_start"] < day_end
            ]
            member_spans[member.pk] = clipped
            break_tiles = []
            break_spans = []
            for br in day_breaks.get(member.pk, []):
                b_start = br.start.astimezone(tz)
                b_end = br.end.astimezone(tz)
                b_top = _pct(b_start, day_start, day_end)
                break_tiles.append(
                    {
                        "break_id": br.pk,
                        "top": b_top,
                        "height": max(
                            _pct(b_end, day_start, day_end) - b_top, 4.0
                        ),
                        "time_label": (
                            f"{_fmt_time(b_start.time())} – "
                            f"{_fmt_time(b_end.time())}"
                        ),
                        "paid": br.paid,
                        "label": "Paid break" if br.paid else "Break",
                        "start_minutes": int(
                            (b_start - day_start).total_seconds() // 60
                        )
                        + DAY_START_HOUR * 60,
                        "minutes": int(
                            (b_end - b_start).total_seconds() // 60
                        ),
                    }
                )
                if b_end > day_start and b_start < day_end:
                    break_spans.append(
                        (max(b_start, day_start), min(b_end, day_end))
                    )
            booked_minutes = _union_minutes(clipped)
            booked_pct = None
            if roster_minutes:
                booked_pct = min(100, int(booked_minutes / roster_minutes * 100 + 0.5))
                total_booked += booked_minutes
                total_roster += roster_minutes
                # Openings close around breaks as well as bookings:
                # busy spans include both, booked minutes stay
                # appointments only — a break is not work sold.
                busy_spans = clipped + break_spans
                for band in bands:
                    in_span = [
                        (max(s, band["_start"]), min(e, band["_end"]))
                        for s, e in busy_spans
                        if e > band["_start"] and s < band["_end"]
                    ]
                    total_openings += _gap_count(in_span, band["_start"], band["_end"])
            overview["appointments"] += len(blocks)
            display_blocks = blocks
            if cat_filter or status_filter:
                display_blocks = [
                    b
                    for b in blocks
                    if (not cat_filter or b["cat_key"] == cat_filter)
                    and (not status_filter or b["status"] == status_filter)
                ]
            # ---- one block per service, Phorest-style ----
            # The grid unit is the appointment: each service is
            # its own block, and blocks that share a row split the
            # column into lanes — services and clients stack side
            # by side, the way the desk is used to seeing the day.
            # The visit still exists where it belongs: in the
            # rail, where a guest's whole stack reads as one.
            tiles = []
            for b in display_blocks:
                tile = dict(b)
                tile["_total"] = b["_amount"]
                tile["top"] = _pct(tile["_start"], day_start, day_end)
                tile["height"] = max(
                    _pct(tile["_end"], day_start, day_end) - tile["top"], 4.0
                )
                tile["time_label"] = (
                    f"{_fmt_time(tile['_start'].astimezone(tz).time())} – "
                    f"{_fmt_time(tile['_end'].astimezone(tz).time())}"
                )
                tile["price_label"] = (
                    _price_label(tile["_total"]) if tile["_total"] is not None else ""
                )
                tile["start_minutes"] = int(
                    (tile["_start"] - day_start).total_seconds() // 60
                )
                tiles.append(tile)
            _assign_lanes(tiles)
            width_factor = min(
                3,
                max((b.get("overlap", 1) for b in tiles), default=1),
            )
            col_total = sum(
                (t["_total"] for t in tiles if t["_total"] is not None),
                Decimal("0"),
            )
            # The agenda still speaks in visits: one entry per
            # chained stack, however many blocks it renders as.
            seen_visits = set()
            for tile in tiles:
                v = visits.get(tile["appointment_id"])
                if v is None or id(v) in seen_visits:
                    continue
                seen_visits.add(id(v))
                v_start = min(a.start for a in v)
                v_end = max(a.end for a in v)
                amounts = [amount_for(a) for a in v]
                priced = [x for x in amounts if x is not None]
                agenda_pool.append(
                    (
                        {
                            "appointment_id": min(v, key=lambda a: a.start).pk,
                            "_start": v_start,
                            "_end": v_end,
                            "time_label": (
                                f"{_fmt_time(v_start.astimezone(tz).time())} – "
                                f"{_fmt_time(v_end.astimezone(tz).time())}"
                            ),
                            "client_name": tile["client_name"],
                            "services": [
                                appointment_service_label(a)
                                for a in v
                            ],
                            "price_label": (
                                _price_label(sum(priced, Decimal("0")))
                                if priced
                                else ""
                            ),
                        },
                        member,
                    )
                )
            staff.append(
                {
                    "member": member,
                    "on_duty": bool(bands),
                    "bands": bands,
                    "shift_label": ", ".join(b["label"] for b in bands),
                    "blocks": tiles,
                    "breaks": break_tiles,
                    "booked_pct": booked_pct,
                    "initials": _initials(member.display_name),
                    "width_factor": width_factor,
                    "level_name": member.staff_level.name
                    if member.staff_level_id
                    else "",
                    "day_total_label": _money_label(col_total),
                    "day_total": col_total,
                    "visits_count": len(seen_visits),
                    "booked_minutes": booked_minutes,
                }
            )
        overview["revenue"] = revenue
        overview["revenue_label"] = _money_label(revenue)
        overview["unpriced"] = unpriced
        overview["openings"] = total_openings
        if total_roster:
            overview["utilization"] = min(
                100, int(total_booked / total_roster * 100 + 0.5)
            )

        # ---- the working book: a column exists only for a stylist
        # who is rostered today or holds appointments. An off, empty
        # chair is not a column; the desk's screen belongs to the
        # day that is actually happening.
        staff = [c for c in staff if c["on_duty"] or c["blocks"]]
        visits_count = sum(c["visits_count"] for c in staff)
        overview["visits"] = visits_count
        if overview["utilization"] is None and staff:
            # No roster to measure against: utilization is booked
            # time across the working chairs over the day window.
            window_minutes = (day_end - day_start).total_seconds() / 60
            booked_all = sum(c["booked_minutes"] for c in staff)
            overview["utilization"] = min(
                100, int(booked_all / (len(staff) * window_minutes) * 100 + 0.5)
            )

        # ---- KPI ribbon facts: each one computed, never styled in
        kpi = {
            "avg_ticket_label": _money_label(revenue / visits_count)
            if visits_count
            else "—",
            # The shared first-days map from the one aggregate
            # pass — the ribbon and the block glow can never
            # disagree about who is new.
            "new_clients": sum(1 for d in first_days.values() if d == day),
        }

        # ---- intelligence strip: real answers from the day itself
        now_moment = timezone.now().astimezone(tz)
        cursor = now_moment if day == today else day_start
        candidates = []
        for col in staff:
            spans = sorted(member_spans.get(col["member"].pk, []))
            probe = max(cursor, day_start)
            found = None
            for span_start, span_end in spans:
                if (
                    span_start > probe
                    and (span_start - probe).total_seconds() / 60 >= 45
                ):
                    found = (probe, col["member"].display_name, span_start)
                    break
                probe = max(probe, span_end)
            if found is None and (day_end - probe).total_seconds() / 60 >= 45:
                found = (probe, col["member"].display_name, day_end)
            if found is not None:
                candidates.append(found)
        if candidates:
            candidates.sort(key=lambda c: c[0])
            o_start, o_name, o_end = candidates[0]
            intel["next_label"] = (
                f"{o_name} — open from {_fmt_time(o_start.astimezone(tz).time())}"
            )
            intel["next_sub"] = (
                f"{_duration_label(int((o_end - o_start).total_seconds() // 60))}"
                " free · first chair open for a 45+ min service"
            )
        top_col = max(staff, key=lambda c: c["day_total"], default=None)
        if top_col is not None:
            intel["top_label"] = (
                f"{top_col['member'].display_name} · {top_col['day_total_label']}"
            )
        intel["completed"] = sum(
            1 for a in day_appts if a.status == Appointment.Status.COMPLETED
        )
        intel["remaining"] = (
            sum(1 for tile, _m in agenda_pool if tile["_end"] > cursor)
            if day == today
            else visits_count
        )

        # ---- the phone agenda: the same visits, chronological
        staff_index = {c["member"].pk: i for i, c in enumerate(staff)}
        ordered = sorted(agenda_pool, key=lambda pair: pair[0]["_start"])
        if day == today:
            for i, (tile, _member) in enumerate(ordered):
                if tile["_end"] > now_moment:
                    agenda_now_index = i
                    break
        agenda = [
            {
                "appointment_id": tile["appointment_id"],
                "time_label": tile["time_label"],
                "client_name": tile["client_name"],
                "services_label": " + ".join(tile["services"]),
                "total_label": tile["price_label"],
                "staff_name": member.display_name,
                "staff_index": staff_index.get(member.pk, 0),
            }
            for tile, member in ordered
        ]

        if day_appts and day_appts[0].pk in rail_payloads:
            default_rail = rail_payloads[day_appts[0].pk]

    now_top = None
    now_label = ""
    if day == today:
        now = timezone.now().astimezone(tz)
        if day_start <= now <= day_end:
            now_top = _pct(now, day_start, day_end)
            now_label = _fmt_time(now.time())

    grid_tracks = ""
    if staff:
        grid_tracks = "var(--gutter) " + " ".join(
            "minmax(calc(var(--colunit) * {0}), {0}fr)".format(c["width_factor"])
            for c in staff
        )

    turn_board = None
    if salon is not None and day == today and not light:
        turn_board = _turn_board(salon, day, tz)

    waitlist_panel = None
    if salon is not None and not light:
        waitlist_panel = _waitlist_panel(salon, day, tz)

    # The strip is about today and tomorrow, so it is built only
    # on today's book: browsing another day must not pay for (or
    # be shown) a different day's holes — the day book loads one
    # day per load (perf law, webui.test_daybook_perf).
    gaps_strip = None
    if salon is not None and not light and day == today:
        gaps_strip = _gaps_strip(salon, members, today, tz)

    context = {
        "nav_key": "daybook",
        "defer_till": defer_till and bool(rail_payloads),
        "day": day,
        "sync_status": SyncStatus.card_for(salon) if not light else None,
        "turn_board": turn_board,
        "waitlist_panel": waitlist_panel,
        "gaps_strip": gaps_strip,
        "day_navigation": _day_navigation(day),
        "today": today,
        "grid_tracks": grid_tracks,
        "day_start_hour": DAY_START_HOUR,
        "day_end_hour": DAY_END_HOUR,
        "hours": hours,
        "week_days": week_days,
        "staff_columns": staff,
        "has_blocks": any(c["blocks"] for c in staff),
        "overview": overview,
        "kpi": kpi,
        "intel": intel,
        "agenda": agenda,
        "agenda_now_index": agenda_now_index,
        "rail": default_rail,
        "rail_data": rail_payloads,
        "checkout_staff": checkout_staff,
        "categories": categories,
        "cat_filter": cat_filter,
        "status_filter": status_filter,
        "status_choices": Appointment.Status.choices,
        "now_top": now_top,
        "now_label": now_label,
        "tz_label": tz.tzname(day_start) if hasattr(tz, "tzname") else "",
    }
    return context



# --- FREE TURN board -----------------------------------------------------
#
# The walk-in turn board lives on today's day book. The queue is
# arrival order (bookings.turns.waiting_queue). Calling is the
# desk's work: the board's per-entry actions always apply. The
# Call next button is the rotation's (bookings.turns.call_next)
# and only exists when the salon has turned rotation on — it is
# off by default, and a guest's requested stylist locks their
# entry to that stylist when it runs. Fairness is shown, not
# hidden: every eligible member's turns taken today sit next to
# the queue, in both modes.

_TURN_ACTIONS = {
    # action key: (label, from-statuses, to-status)
    "seat": ("Seat", (TurnEntry.Status.WAITING, TurnEntry.Status.CALLED),
             TurnEntry.Status.IN_SERVICE),
    "pass": ("Pass", (TurnEntry.Status.WAITING, TurnEntry.Status.CALLED),
             TurnEntry.Status.PASSED),
    "left": ("Left", (TurnEntry.Status.WAITING, TurnEntry.Status.CALLED,
                      TurnEntry.Status.IN_SERVICE), TurnEntry.Status.LEFT),
    "done": ("Done", (TurnEntry.Status.IN_SERVICE,), TurnEntry.Status.DONE),
}


def _turn_actions_for(status):
    actions = [
        {"key": key, "label": label}
        for key, (label, from_statuses, _to) in _TURN_ACTIONS.items()
        if status in from_statuses
    ]
    if status in (TurnEntry.Status.WAITING, TurnEntry.Status.CALLED):
        # Book is not a status move — it converts the turn into a
        # day-book appointment (bookings.turns.convert_to_appointment)
        # and is handled specially in day_book_turn_action.
        actions.append({"key": "book", "label": "Book"})
    return actions


def _turn_board(salon, day, tz):
    """Today's FREE TURN board for ``salon``: queue, floor, rotation."""

    def row(entry):
        return {
            "entry": entry,
            "service_name": entry.service.name if entry.service_id else "",
            "requested_name": (
                entry.requested_staff.display_name
                if entry.requested_staff_id else ""
            ),
            "assigned_name": (
                entry.assigned_staff.display_name
                if entry.assigned_staff_id else ""
            ),
            "status_label": entry.get_status_display(),
            "arrived_label": _fmt_time(entry.created_at.astimezone(tz).time()),
            "actions": _turn_actions_for(entry.status),
        }

    waiting = list(
        waiting_queue(salon).select_related("service", "requested_staff")
    )
    floor = list(
        TurnEntry.objects.filter(
            salon=salon,
            status__in=(TurnEntry.Status.CALLED, TurnEntry.Status.IN_SERVICE),
            created_at__date=day,
        )
        .select_related("service", "assigned_staff")
        .order_by("created_at", "pk")
    )
    rotation_enabled = salon.turn_rotation_enabled
    head_service = waiting[0].service if waiting else None
    # One grouped pass carries every member's fairness facts —
    # the rotation reads it and so do the counters, instead of a
    # count (and, inside next_up, a latest-row lookup) per member.
    taken = taken_map(salon, day)
    up = (
        next_up(salon, day, service=head_service, taken=taken)
        if rotation_enabled
        else None
    )
    counters = [
        {
            "member": member,
            "taken": taken.get(member.pk, (0, None))[0],
            "is_next": up is not None and member.pk == up.pk,
        }
        for member in eligible_staff(salon, day)
    ]
    return {
        "waiting": [row(e) for e in waiting],
        "floor": [row(e) for e in floor],
        "rotation_enabled": rotation_enabled,
        "next_up_name": up.display_name if up is not None else "",
        "counters": counters,
    }


@require_POST
def day_book_turn_call_next(request):
    """Call the next turn entry, per the rotation (a no-op when
    the salon's turn rotation is off — call_next enforces it)."""
    salon = Salon.objects.order_by("id").first()
    if salon is not None:
        today = timezone.now().astimezone(_tz(salon)).date()
        call_next(salon, today)
    return redirect("webui:daybook")


@require_POST
def day_book_turn_action(request, entry_id):
    """Move one turn entry: seat / pass / left / done, or book it.

    Only the transitions the board offers for the entry's current
    status land; anything else is ignored (the desk is redirected
    back to the board either way, like the till's form posts).
    """
    salon = Salon.objects.order_by("id").first()
    entry = (
        TurnEntry.objects.filter(pk=entry_id, salon=salon).first()
        if salon is not None
        else None
    )
    if entry is None:
        return HttpResponseNotFound("no such turn entry")
    if request.POST.get("action") == "book":
        # One tap: the turn becomes a day-book appointment. A
        # refusal (no service or no stylist yet, already booked)
        # leaves the entry exactly as it was — the desk is
        # redirected back to the board either way.
        try:
            convert_to_appointment(entry)
        except ValueError:
            pass
        return redirect("webui:daybook")
    spec = _TURN_ACTIONS.get(request.POST.get("action", ""))
    if spec is not None and entry.status in spec[1]:
        entry.status = spec[2]
        entry.updated_at = timezone.now()
        fields = ["status", "updated_at"]
        if request.POST.get("action") == "seat":
            entry.seated_at = timezone.now()
            fields.append("seated_at")
        entry.save(update_fields=fields)
    return redirect("webui:daybook")


# --- Waitlist panel -------------------------------------------------------
#
# The waitlist lives on the day book for the date the guests are
# hoping for: when an appointment that day is cancelled, the
# matching entries are right there and the desk offers the slot.
# Offer marks the offer, Book turns the entry into the real
# appointment that fills the slot (bookings.waitlist), Leave
# takes the guest off the list. No messaging — the desk makes
# the call; this panel is the list they work from.

_WAITLIST_ACTIONS = {
    # action key: (label, from-statuses, to-status)
    "offer": ("Offer", (WaitlistEntry.Status.WAITING,),
              WaitlistEntry.Status.OFFERED),
    "leave": ("Leave", (WaitlistEntry.Status.WAITING,
                        WaitlistEntry.Status.OFFERED),
              WaitlistEntry.Status.LEFT),
}


def _waitlist_panel(salon, day, tz):
    """The waitlist for ``day`` at ``salon``: who's still hoping."""

    def row(entry):
        return {
            "entry": entry,
            "service_name": entry.service.name if entry.service_id else "",
            "preferred_name": (
                entry.preferred_staff.display_name
                if entry.preferred_staff_id else ""
            ),
            "status_label": entry.get_status_display(),
            "joined_label": _fmt_time(entry.created_at.astimezone(tz).time()),
            "actions": [
                {"key": key, "label": label}
                for key, (label, from_statuses, _to)
                in _WAITLIST_ACTIONS.items()
                if entry.status in from_statuses
            ],
        }

    entries = (
        WaitlistEntry.objects.filter(
            salon=salon, target_date=day,
            status__in=(
                WaitlistEntry.Status.WAITING, WaitlistEntry.Status.OFFERED,
            ),
        )
        .select_related("service", "preferred_staff")
        .order_by("created_at", "pk")
    )
    staff = StaffMember.objects.filter(salon=salon, active=True)
    return {
        "day": day,
        "rows": [row(e) for e in entries],
        "staff": staff,
    }


@require_POST
def day_book_waitlist_action(request, entry_id):
    """Work one waitlist entry: offer / leave, or book the slot.

    Book is not a status move — it creates the appointment with
    the stylist and start time the desk posts (the freed slot),
    via bookings.waitlist.book_waitlist_entry. A refusal (wrong
    status, another salon's stylist, a start off the entry's
    date) leaves the entry exactly as it was; the desk is
    redirected back to the book either way.
    """
    from bookings.waitlist import WaitlistError, book_waitlist_entry

    salon = Salon.objects.order_by("id").first()
    entry = (
        WaitlistEntry.objects.filter(pk=entry_id, salon=salon).first()
        if salon is not None
        else None
    )
    if entry is None:
        return HttpResponseNotFound("no such waitlist entry")
    action = request.POST.get("action", "")
    if action == "book":
        member = StaffMember.objects.filter(
            pk=request.POST.get("staff") or None, salon=salon,
        ).first()
        try:
            hour, minute = (
                int(p) for p in request.POST.get("time", "").split(":")
            )
            start = datetime.datetime.combine(
                entry.target_date, datetime.time(hour, minute),
                tzinfo=_tz(salon),
            )
        except ValueError:
            start = None
        if member is not None and start is not None:
            try:
                book_waitlist_entry(entry, staff_member=member, start=start)
            except WaitlistError:
                pass
        return redirect("webui:daybook")
    spec = _WAITLIST_ACTIONS.get(action)
    if spec is not None and entry.status in spec[1]:
        entry.status = spec[2]
        entry.save(update_fields=["status", "updated_at"])
    return redirect("webui:daybook")


def day_book(request):
    return render(request, "webui/daybook.html", _day_book_context(request))


def day_book_fragment(request):
    """The day book's content without the app chrome.

    The client fetches this when the desk selects a new day or
    refreshes the current day.
    """
    return render(request, "webui/_daybook_main.html", _day_book_context(request))


def day_book_history(request, appointment_id):
    """Render the selected guest's six most recent appointments on demand."""
    salon = _first_salon()
    if salon is None:
        return HttpResponseNotFound("no such appointment")
    staff = dict(StaffMember.objects.filter(salon=salon).values_list("pk", "active"))
    active_staff_ids = [member_id for member_id, active in staff.items() if active]
    client_id = (
        Appointment.objects.filter(pk=appointment_id, staff_member_id__in=active_staff_ids)
        .exclude(status=Appointment.Status.CANCELLED)
        .values_list("client_id", flat=True)
        .first()
    )
    if client_id is None or not Client.objects.filter(pk=client_id, salon=salon).exists():
        return HttpResponseNotFound("no such appointment")
    tz = _tz(salon)
    appointments = (
        Appointment.objects.filter(client_id=client_id, staff_member_id__in=staff)
        .only("staff_member", "service", "service_name", "additional_services", "start", "status")
        .prefetch_related("staff_member", "service")
        .order_by("-start", "-pk")[:6]
    )
    history = []
    for appointment in appointments:
        local_start = appointment.start.astimezone(tz)
        history.append({
            "date_label": _fmt_date_label(local_start),
            "time_label": _fmt_time(local_start.time()),
            "service": appointment_service_label(appointment),
            "stylist": appointment.staff_member.display_name,
            "status_label": appointment.get_status_display(),
        })
    response = render(request, "webui/_rail_history.html", {"history": history})
    response["Cache-Control"] = "private, no-store"
    return response


def _resize_minimum(appt):
    extras = appt.additional_services or []
    if extras:
        return extras[-1].get("offset_minutes", 0) + 5
    return 5


def _resize_appointment(appt, data):
    tz = _tz(appt.staff_member.salon)
    start = appt.start.astimezone(tz)
    midnight = datetime.datetime.combine(start.date(), datetime.time.min, tzinfo=tz)
    end = appt.end.astimezone(tz)
    before = int((end - midnight).total_seconds() // 60)
    target = data.get("end_minutes")
    if type(target) is not int or not 0 < target <= 1440 or target % 5:
        return {"error": "Choose an end time on the five-minute grid."}, 400
    if (data.get("date") != start.date().isoformat() or
            data.get("expected_start_minutes") != start.hour * 60 + start.minute or
            not 0 < before <= 1440 or appt.status in ("cancelled", "no_show")):
        return {"error": "This appointment changed. Refresh the Daybook."}, 409
    new_end = midnight + datetime.timedelta(minutes=target)
    if new_end - start < datetime.timedelta(minutes=_resize_minimum(appt)):
        return {"error": "Leave at least five minutes for the final service."}, 400
    if target != before:
        if data.get("expected_end_minutes") != before or not Appointment.objects.filter(
            pk=appt.pk, start=appt.start, end=appt.end, updated_at=appt.updated_at,
        ).update(end=new_end, updated_at=timezone.now()):
            return {"error": "This appointment changed. Refresh the Daybook."}, 409
    return {"ok": True, "end_minutes": target}, 200


@require_POST
def day_book_resize(request):
    try:
        data = json.loads(request.body)
        appt = Appointment.objects.select_related("staff_member__salon").get(pk=int(data["appointment_id"]))
    except (ValueError, TypeError, KeyError, UnicodeDecodeError):
        return JsonResponse({"error": "Invalid appointment."}, status=400)
    except Appointment.DoesNotExist:
        return JsonResponse({"error": "Appointment no longer available."}, status=404)
    result, status = _resize_appointment(appt, data)
    return JsonResponse(result, status=status)


@require_POST
def day_book_move(request):
    """Persist a drag on the day book.

    The dragged unit is the block the hand grabbed: one
    appointment (one service), exactly as the grid renders it.
    The start snaps to 5 minutes. Overlaps are allowed — the
    book renders stacked blocks in lanes rather than pretending
    they cannot happen — so a drop always saves; the client
    re-reads the day fragment and shows the truth.
    """
    try:
        payload = json.loads(request.body.decode("utf-8"))
        anchor_id = int(payload["appointment_id"])
        member_id = int(payload["staff_member_id"])
        start_minutes = int(payload["start_minutes"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    anchor = (
        Appointment.objects.select_related("staff_member", "client")
        .filter(pk=anchor_id)
        .first()
    )
    if anchor is None:
        return JsonResponse({"ok": False, "error": "no such appointment"}, status=404)
    salon = anchor.staff_member.salon
    member = StaffMember.objects.filter(pk=member_id, salon=salon, active=True).first()
    if member is None:
        return JsonResponse({"ok": False, "error": "no such stylist"}, status=404)
    snapped = _do_move(anchor, member, start_minutes, _tz(salon))
    return JsonResponse({"ok": True, "moved": 1, "start_minutes": snapped})


def _do_move(anchor, member, start_minutes, tz):
    """The move itself, shared by the single-op endpoint and the
    batch drain: snap to 5 minutes, clamp inside the day, keep
    the duration, save. Returns the snapped start minute."""
    local_day = anchor.start.astimezone(tz).date()
    duration_minutes = (anchor.end - anchor.start).total_seconds() / 60
    snapped = int(round(start_minutes / 5.0)) * 5
    snapped = max(0, min(snapped, int(24 * 60 - duration_minutes)))
    new_start = datetime.datetime.combine(local_day, datetime.time(0), tzinfo=tz) + (
        datetime.timedelta(minutes=snapped)
    )
    delta = new_start - anchor.start
    anchor.start += delta
    anchor.end += delta
    anchor.staff_member = member
    # Every desk write stamps itself: the pack version is
    # (count, max updated_at), and a save that leaves updated_at
    # untouched leaves the version standing still — clients
    # polling with their stamp are told "nothing changed" and
    # the mirror never converges on the write. update_fields
    # saves do not move auto_now on their own; the write must.
    anchor.updated_at = timezone.now()
    anchor.save(update_fields=["start", "end", "staff_member", "updated_at"])
    return snapped


@transaction.atomic
def _check_in_guest(appt):
    """Record arrival for this guest's scheduled services on the salon-local day."""
    if appt.status not in ("booked", "confirmed", "arrived"):
        return f"cannot move {appt.status} to arrived"
    salon = appt.staff_member.salon
    tz = _tz(salon)
    day = appt.start.astimezone(tz).date()
    midnight = datetime.datetime.combine(day, datetime.time.min, tzinfo=tz)
    members = list(StaffMember.objects.filter(salon=salon).values_list("pk", flat=True))
    eligible = Appointment.objects.filter(
        client_id=appt.client_id, staff_member_id__in=members, start__gte=midnight,
        start__lt=midnight + datetime.timedelta(days=1), status__in=("booked", "confirmed"),
    )
    # Claim rows in a stable order. A retry or a second desk must not ping
    # twice or roll a service that has already started back to 'arrived'.
    for pk, member_id in list(eligible.order_by("pk").values_list("pk", "staff_member_id")):
        if eligible.filter(pk=pk).update(status="arrived", updated_at=timezone.now()):
            StaffNotification.objects.create(staff_member_id=member_id, appointment_id=pk, kind="arrived")
    return None


def _do_status(appt, target):
    if target == Appointment.Status.ARRIVED:
        return _check_in_guest(appt)
    allowed = {s for s, _label, _p in _STATUS_ACTIONS.get(appt.status, [])}
    if target not in allowed:
        return f"cannot move {appt.status} to {target}"
    appt.status = target
    appt.updated_at = timezone.now()
    appt.save(update_fields=["status", "updated_at"])
    return None


def _do_price(appt, raw):
    """Set (or clear) an appointment's own price from the card.

    The card's word becomes ``price_override`` — the book row is
    never touched. An empty value clears the override and the
    book speaks again. Money is validated as money: finite,
    non-negative, cent-quantized, never via float.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        appt.price_override = None
        appt.updated_at = timezone.now()
        appt.save(update_fields=["price_override", "updated_at"])
        return None
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return "price is not a number"
    if not value.is_finite():
        return "price is not a number"
    if value < 0:
        return "price cannot be negative"
    if value > Decimal("99999.99"):
        return "price is too large"
    appt.price_override = value.quantize(Decimal("0.01"))
    appt.updated_at = timezone.now()
    appt.save(update_fields=["price_override", "updated_at"])
    return None


def _do_note(appt, op):
    """Create or edit a note from the client card.

    Two kinds, never blurred: scope ``appt`` writes an
    appointment-only note on this appointment; scope ``client``
    writes the persistent client record note. An edit must name
    a note that belongs to its target — the card can never reach
    another visit's or another client's words.
    """
    scope = str(op.get("scope") or "")
    body = str(op.get("body") or "").strip()
    if scope not in ("appt", "client"):
        return "unknown note scope"
    if not body:
        return "note cannot be empty"
    if len(body) > 2000:
        return "note is too long"
    note_id = op.get("note_id")
    if scope == "appt":
        model, owner = AppointmentNote, {"appointment": appt}
    else:
        model, owner = ClientNote, {"client": appt.client}
    if note_id in (None, ""):
        # Replay guard: the tab's durable queue can re-send an
        # add whose ack died with the tab. An identical note on
        # the same target written moments ago IS that add — not
        # a second note the desk meant to write twice.
        recent = timezone.now() - datetime.timedelta(minutes=15)
        if not model.objects.filter(
            body=body, created_at__gte=recent, **owner
        ).exists():
            model.objects.create(body=body, **owner)
        return None
    note = model.objects.filter(pk=int(note_id), **owner).first()
    if note is None:
        return "no such note"
    note.body = body
    note.save(update_fields=["body"])
    return None


def _chain_echo(data):
    """The drain's chain stamp, echoed back: the client
    store's journal chain — its engine's sequence and head
    hash — as it stood when the batch was built. The node
    attests receipt: ``chain_ok`` says the stamp arrived
    whole and well-formed. Continuity across drains is the
    client's chain to prove; this echo is its receipt, and
    a stamp that returns different is a broken word, treated
    like any other. A drain from an older client carries no
    stamp and gets ``(None, False)`` — received, not
    attested."""
    chain = data.get("chain") if isinstance(data, dict) else None
    if not isinstance(chain, dict):
        return None, False
    seq, head = chain.get("seq"), chain.get("head")
    ok = (
        isinstance(seq, int)
        and not isinstance(seq, bool)
        and seq >= 0
        and isinstance(head, str)
        and bool(head)
    )
    return ({"seq": seq, "head": head} if ok else None), ok


@require_POST
def day_book_apply(request):
    """The drain: a batch of ops from a client's embedded store.

    The founder's two-stage design — the tab's in-memory NEDB
    holds the app and plays instantly; this endpoint is the
    persistence stage the op queue drains into, in bulk. Each op
    is applied under exactly the single-op rules (same snap, same
    transition table) and reported individually: one bad op never
    poisons the batch, and the client learns per-op truth so it
    can converge — acked ops are provenance, failed ops are
    re-read from the server's book.
    """
    try:
        payload = json.loads(request.body.decode("utf-8"))
        ops = payload["ops"]
        if not isinstance(ops, list) or len(ops) > 100:
            raise ValueError("ops must be a list of at most 100")
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    results = []
    # Pack-entry facts for the batch's births, built once per
    # (salon, day) and kept true as the drain proceeds: a batch
    # of creates used to pay the entry builder's full set of
    # scans per birth.
    entry_facts = {}
    for index, op in enumerate(ops):
        result = {"i": index, "ok": False}
        try:
            kind = str(op["kind"])
            if kind == "create":
                # A birth, not a play on an existing row: the
                # store created the doc under a temporary ref
                # and the drain carries the booking itself. The
                # answer names the real id and carries the true
                # pack entry, so the store renames its doc and
                # every later play rides on the real id.
                error, created, _day = _do_create(op)
                if error:
                    result["error"] = error
                else:
                    salon = created.staff_member.salon
                    tz = _tz(salon)
                    day = created.start.astimezone(tz).date()
                    key = (salon.pk, day)
                    facts = entry_facts.get(key)
                    if facts is None or (
                        created.client_id not in facts["client_ids"]
                    ):
                        covered = (
                            facts["client_ids"] if facts else set()
                        ) | {created.client_id}
                        facts = entry_facts[key] = _day_entry_facts(
                            salon, day, covered
                        )
                        facts["client_ids"] = covered
                    result["ok"] = True
                    result["id"] = created.pk
                    result["entry"] = _pack_entry_for(
                        salon, created, tz, day_facts=facts
                    )
                    # Keep the batch's facts true for the births
                    # still to come: this row joins its day's
                    # sibling groups (later visits chain off it),
                    # and it is a prior appointment for every
                    # later day the batch touches.
                    group = facts["siblings"].setdefault(
                        (created.client_id, created.staff_member_id), []
                    )
                    if all(a.pk != created.pk for a in group):
                        group.append(created)
                        group.sort(key=lambda a: (a.start, a.pk))
                    for (other_salon, other_day), other in entry_facts.items():
                        if other_salon != salon.pk or other_day == day:
                            continue
                        other_start = datetime.datetime.combine(
                            other_day, datetime.time.min, tzinfo=tz
                        )
                        if created.start < other_start:
                            other["prior_client_ids"].add(created.client_id)
                results.append(result)
                continue
            appt = Appointment.objects.select_related("staff_member").filter(
                pk=int(op["id"])
            ).first()
            if appt is None:
                result["error"] = "no such appointment"
            elif kind == "resize":
                outcome, _ = _resize_appointment(appt, op)
                result.update(outcome)
            elif kind == "move":
                salon = appt.staff_member.salon
                member = StaffMember.objects.filter(
                    pk=int(op["staff_member_id"]), salon=salon, active=True
                ).first()
                if member is None:
                    result["error"] = "no such stylist"
                else:
                    result["start_minutes"] = _do_move(
                        appt, member, int(op["start_minutes"]), _tz(salon)
                    )
                    result["ok"] = True
            elif kind == "status":
                error = _do_status(appt, str(op["status"]))
                if error:
                    result["error"] = error
                else:
                    result["ok"] = True
            elif kind == "price":
                error = _do_price(appt, op.get("price"))
                if error:
                    result["error"] = error
                else:
                    result["ok"] = True
            elif kind == "note":
                error = _do_note(appt, op)
                if error:
                    result["error"] = error
                else:
                    result["ok"] = True
            else:
                result["error"] = f"unknown op kind {kind}"
        except (ValueError, KeyError, TypeError) as exc:
            result["error"] = f"bad op: {exc}"
        results.append(result)
    return JsonResponse(
        {
            "ok": all(r["ok"] for r in results),
            "results": results,
            "chain": _chain_echo(payload)[0],
            "chain_ok": _chain_echo(payload)[1],
        }
    )


@require_POST
def day_book_status(request):
    """Move an appointment along the desk's status flow.

    Check In is the first step: booked/confirmed -> arrived ->
    in_service -> completed, with no-show and cancel offered
    where the desk needs them. Only the transitions the rail
    offers are accepted; anything else is a 400, because a status
    the desk cannot explain should never land silently.
    """
    try:
        payload = json.loads(request.body.decode("utf-8"))
        appt_id = int(payload["appointment_id"])
        target = str(payload["status"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    appt = Appointment.objects.filter(pk=appt_id).first()
    if appt is None:
        return JsonResponse({"ok": False, "error": "no such appointment"}, status=404)
    error = _do_status(appt, target)
    if error:
        return JsonResponse({"ok": False, "error": error}, status=400)
    return JsonResponse(
        {"ok": True, "status": target, "status_label": _STATUS_LABELS.get(target, target)}
    )


@require_POST
def day_book_price(request):
    """Single-op price write (the batch drain's twin).

    Same law as the apply endpoint's price kind: the value lands
    as the appointment's own override, or clears it when empty.
    """
    try:
        payload = json.loads(request.body.decode("utf-8"))
        appt_id = int(payload["appointment_id"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    appt = Appointment.objects.filter(pk=appt_id).first()
    if appt is None:
        return JsonResponse({"ok": False, "error": "no such appointment"}, status=404)
    error = _do_price(appt, payload.get("price"))
    if error:
        return JsonResponse({"ok": False, "error": error}, status=400)
    return JsonResponse(
        {"ok": True, "price": str(appt.price_override) if appt.price_override is not None else ""}
    )


def _visit_for(appt):
    """The visit a checkout settles: the appointment's own chain
    under the day book's rule (same client + stylist, chained
    while the gap stays within VISIT_GAP)."""
    salon = appt.staff_member.salon
    tz = _tz(salon)
    day = appt.start.astimezone(tz).date()
    midnight = datetime.datetime.combine(day, datetime.time.min, tzinfo=tz)
    rows = list(
        Appointment.objects.filter(
            client_id=appt.client_id,
            staff_member_id=appt.staff_member_id,
            start__lt=midnight + datetime.timedelta(days=1),
            end__gt=midnight,
        )
        .exclude(status=Appointment.Status.CANCELLED)
        .select_related("service", "staff_member")
        .order_by("start")
    )
    for visit in _appointment_chains(rows):
        if any(item.pk == appt.pk for item in visit):
            return visit
    return [appt]


def _checkout_id(value):
    if type(value) not in (int, str):
        raise ValueError
    pk = int(value)
    if not 0 < pk < 2**63:
        raise ValueError
    return pk


def _till_discount(spec, base):
    """One till discount entry (DISC-1) as an amount against ``base``.

    ``spec`` is ``{"mode": "percent"|"amount", "value": ...}`` from
    the checkout panel: a percent converts against ``base`` (the
    line's or the ticket's subtotal), an amount is taken as-is.
    The result is only ever written through the existing discount
    fields / ``checkout.sales.apply_discount`` — no new path. The
    engine rule is enforced here, before any sale exists: never
    negative, a percent never over 100, and never more than the
    amount discounted.
    """
    if spec is None:
        return Decimal("0.00")
    if not isinstance(spec, dict):
        raise ValueError("bad discount")
    mode = str(spec.get("mode") or "amount")
    raw = spec.get("value")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return Decimal("0.00")
    if isinstance(raw, (bool, float)):
        raise ValueError("bad discount")
    try:
        value = Decimal(raw)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("bad discount") from None
    if value < 0:
        raise ValueError("discount_amount must not be negative")
    if mode == "percent":
        if value > 100:
            raise ValueError("discount percent must not exceed 100")
        amount = (base * value / Decimal("100")).quantize(
            Decimal("0.01"), rounding="ROUND_HALF_UP"
        )
    elif mode == "amount":
        amount = value.quantize(Decimal("0.01"), rounding="ROUND_HALF_UP")
    else:
        raise ValueError("bad discount mode")
    if amount > base:
        raise ValueError(
            "discount_amount must not exceed the amount it discounts"
        )
    return amount


def _checkout_visit(appt, additional_ids):
    """Expand the default stack only with explicitly requested adjacent lines."""
    visit = _visit_for(appt)
    if additional_ids is None:
        return visit
    if not isinstance(additional_ids, list):
        raise ValueError("bad additional service lines")
    try:
        requested = {_checkout_id(value) for value in additional_ids}
    except ValueError:
        raise ValueError("bad additional service lines") from None
    requested.difference_update(item.pk for item in visit)
    if not requested:
        return visit
    salon = appt.staff_member.salon
    tz = _tz(salon)
    day = appt.start.astimezone(tz).date()
    midnight = datetime.datetime.combine(day, datetime.time.min, tzinfo=tz)
    additions = list(
        Appointment.objects.filter(
            pk__in=requested,
            client_id=appt.client_id,
            staff_member__salon=salon,
            start__gte=midnight,
            start__lt=midnight + datetime.timedelta(days=1),
        )
        .exclude(status__in=CHECKOUT_INELIGIBLE_STATUSES)
        .select_related("service", "staff_member")
    )
    if len(additions) != len(requested):
        raise ValueError("select open services for this guest on the same day")
    combined = sorted(visit + additions, key=lambda item: (item.start, item.pk))
    if len(next(_appointment_chains(combined))) != len(combined):
        raise ValueError("added services must be part of the same visit")
    return combined


def _lock_checkout_visit(appt, visit, additional_ids):
    """Lock candidate rows in canonical order, then re-read the visit."""
    expected_ids = {item.pk for item in visit}
    locked_ids = set(
        Appointment.objects.filter(pk__in=expected_ids).order_by("pk")
        .select_for_update().values_list("pk", flat=True)
    )
    if locked_ids != expected_ids:
        raise ValueError("visit changed; reopen checkout")
    appt.refresh_from_db()
    current = _checkout_visit(appt, additional_ids)
    if {item.pk for item in current} != expected_ids:
        raise ValueError("visit changed; reopen checkout")
    return current


def _checkout_service_performers(salon, service_lines, raw_assignments):
    """Resolve optional service-line overrides before any sale is written."""
    by_appointment = {key: item.staff_member_id for item, key, *_ in service_lines}
    if raw_assignments is None:
        return by_appointment
    if not isinstance(raw_assignments, dict):
        raise ValueError("bad service performer assignments")
    overrides = {}
    for appointment_id, value in raw_assignments.items():
        if appointment_id not in by_appointment:
            raise ValueError("service line is not on this visit")
        if value is None:
            continue
        try:
            overrides[appointment_id] = _checkout_id(value)
        except ValueError:
            raise ValueError("invalid service performer") from None
    requested = set(overrides.values())
    if requested:
        valid = set(
            StaffMember.objects.filter(pk__in=requested, salon=salon, active=True)
            .values_list("pk", flat=True)
        )
        if valid != requested:
            raise ValueError("select an active staff member from this salon")
    by_appointment.update(overrides)
    return by_appointment


def _do_checkout(appt, payload, *, lock_rows=False):
    """Settle a visit: sale + items + tender + stock + receipt.

    The one checkout law for the day book (and any future POS
    surface): services price through the day book's own lookup
    — a card price override wins — products snapshot the
    catalogue price, tender runs through the provider-agnostic
    interface (cash at the till, or an external tender the
    salon settles on its own terminal; core moves no money and
    names no vendor), stock leaves the shelf as SALE movements,
    the receipt snapshots at issue, and the visit's
    appointments complete carrying the write stamp every other
    write carries. Returns (error, sale, pending).

    One tender defers: GoDaddy. Its charge is born only inside
    the GoDaddy Commerce app, so checkout records the sale and
    its items, puts the ticket into the awaiting state
    (``checkout.godaddy.begin_godaddy_payment``) and returns the
    pending payment as the third value — no stock moves, no
    receipt issues, no appointment completes until the
    reconciler matches the charge GoDaddy reports and settles
    the ticket with the real transaction id.

    Held deposits on the visit are value already paid
    (:mod:`checkout.deposits`): they settle as their own
    ``deposit`` tender, and only what is still due is charged —
    or, for GoDaddy, keyed in — through the chosen tender. On
    the deferred route the deposits reserve against the ticket
    and apply when its charge lands; deposits covering the
    visit in full settle the sale on the spot, with no charge
    and no ticket at all.

    A gift card the guest hands over (``gift_card_code``) is
    the same shape of value — the salon's own liability, held
    since the card was sold — and settles the same way through
    :mod:`checkout.giftcards`: looked up salon-scoped and
    refused cleanly when the code is foreign, spent, or
    exhausted, applied up to what is still due after deposits,
    and recorded as its own ``gift_card`` tender on the sale.

    A package session (``client_package_id``) is the third
    shape of held value, through :mod:`checkout.packages`: the
    client's bundle for this appointment's service, validated
    before any sale exists (foreign, another client's, another
    service's, or exhausted all refuse cleanly), settling this
    appointment's service line in full as its own ``package``
    tender. A membership the client holds (``apply_membership``)
    is not held value but a recorded discount: each service
    line it covers carries its percent as the line's ordinary
    ``discount_amount``, computed by the same module — no
    parallel discount path.
    """
    from catalog.models import Product, StockMovement
    from checkout.deposits import (
        apply_deposits,
        held_total,
        reserve_deposits,
    )
    from checkout.giftcards import (
        apply_gift_card,
        card_refusal,
        lookup_card,
    )
    from checkout.packages import (
        apply_package_session,
        membership_discount,
        package_refusal,
    )
    from checkout.godaddy import begin_godaddy_payment
    from checkout.models import Payment, Sale, SaleItem
    from checkout.payments import CashProvider, ExternalTenderProvider
    from checkout.receipts import build_receipt

    salon = appt.staff_member.salon
    method = str(payload.get("method") or "cash")
    providers = {
        "cash": (CashProvider, Payment.Method.CASH),
        "external": (ExternalTenderProvider, Payment.Method.EXTERNAL),
    }
    if method != "godaddy" and method not in providers:
        return "unknown tender", None, None
    if "switch_sale_id" in payload:
        from checkout.godaddy import switch_pending_tender

        try:
            sale = switch_pending_tender(int(payload["switch_sale_id"]), appt, method)
        except (TypeError, ValueError) as exc:
            return str(exc), None, None
        return None, sale, None
    gift_card = None
    gift_code = str(payload.get("gift_card_code") or "").strip()
    if gift_code:
        # A gift card is this salon's own liability: the code
        # must be one of this salon's cards, active, with value
        # left — refused here, before any sale exists, in the
        # same clean way as every other checkout refusal.
        gift_card, lookup_error = lookup_card(salon, gift_code)
        refusal = lookup_error or card_refusal(gift_card, gift_code)
        if refusal:
            return refusal, None, None
    bundle = None
    bundle_id = payload.get("client_package_id")
    if bundle_id:
        # A package session is this salon's own liability too:
        # the bundle must be this client's, for this
        # appointment's service, with a session left — refused
        # here, before any sale exists, like the gift card.
        from checkout.models import ClientPackage

        try:
            bundle_pk = int(bundle_id)
        except (TypeError, ValueError):
            return "no such package for this client", None, None
        bundle = (
            ClientPackage.objects.filter(
                pk=bundle_pk, package__salon=salon
            )
            .select_related("package", "package__service")
            .first()
        )
        refusal = package_refusal(
            bundle, client=appt.client, service=appt.service
        )
        if refusal:
            return refusal, None, None
    try:
        additional_ids = payload.get("additional_appointment_ids")
        visit = _checkout_visit(appt, additional_ids)
        if lock_rows:
            visit = _lock_checkout_visit(appt, visit, additional_ids)
    except ValueError as exc:
        return str(exc), None, None
    if any(a.status == Appointment.Status.CANCELLED for a in visit):
        return "appointment has been cancelled", None, None
    # A COMPLETED service never refuses checkout (Mark,
    # 2026-12-01): complete means the guest is at the counter
    # ready to pay. What refuses is a completed SALE on the
    # visit — the guard just below — so a settled visit can
    # never be billed twice, while a finished-but-unpaid one
    # always can.
    if any(a.status == Appointment.Status.NO_SHOW for a in visit):
        return "visit has a no-show", None, None
    related_sales = dict(
        SaleItem.objects.filter(
            appointment_id__in=[item.pk for item in visit],
            sale__status__in=(Sale.Status.OPEN, Sale.Status.COMPLETED),
        ).values_list("sale_id", "sale__status")
    )
    if Sale.Status.COMPLETED in related_sales.values():
        return "service is already on a completed sale", None, None
    if related_sales:
        existing = Payment.objects.filter(
            sale_id__in=related_sales, method=Payment.Method.GODADDY,
            status__in=(Payment.Status.PENDING, Payment.Status.COMPLETED),
        ).first()
        if existing:
            can_resume = (
                len(related_sales) == 1 and existing.status == Payment.Status.PENDING
                and SaleItem.objects.filter(sale_id=existing.sale_id, appointment=appt).exists()
            )
            return ("service is already on a GoDaddy checkout ticket",
                    None, existing if can_resume else None)
    prices, base_level_id = _price_lookup(salon)
    service_lines = []
    for item in visit:
        for key, service_id, name, _, amount in _priced_appointment_services(
            item, prices, base_level_id
        ):
            if amount is None:
                return f"unpriced service on the visit: {name or 'service'}", None, None
            service_lines.append((item, key, service_id, name, amount))
    try:
        performers = _checkout_service_performers(
            salon, service_lines, payload.get("service_performers")
        )
    except ValueError as exc:
        return str(exc), None, None
    product_lines = []
    for raw in payload.get("products") or []:
        try:
            product_id, qty = int(raw["product_id"]), int(raw["qty"])
        except (KeyError, TypeError, ValueError):
            return "bad product line", None, None
        if qty < 1 or qty > 99:
            return "bad quantity", None, None
        product = Product.objects.filter(
            pk=product_id, salon=salon, active=True
        ).first()
        if product is None:
            return "no such product", None, None
        product_lines.append((product, qty))
    # Till discounts (DISC-1): per-line entries keyed by appointment
    # id for services and carried on each product line, plus one
    # whole-ticket entry. Every figure is resolved and validated
    # here, before any sale exists, then written through the
    # existing discount_amount fields / apply_discount below.
    want_membership = bool(payload.get("apply_membership"))
    try:
        raw_line_discounts = payload.get("line_discounts") or {}
        if not isinstance(raw_line_discounts, dict):
            raise ValueError("bad discount")
        service_discounts = {}
        discount_services = Service.objects.in_bulk(
            {service_id for _, _, service_id, _, _ in service_lines if service_id is not None}
        ) if want_membership else {}
        for a, key, service_id, _, amount in service_lines:
            discount = Decimal("0")
            membership = None
            if want_membership:
                membership, discount = membership_discount(
                    appt.client, discount_services.get(service_id), amount
                )
            manual = _till_discount(
                raw_line_discounts.get(key), amount
            )
            if discount + manual > amount:
                raise ValueError(
                    "discount_amount must not exceed the amount it discounts"
                )
            service_discounts[key] = (membership, discount + manual, discount)
        product_discounts = []
        raw_products = payload.get("products") or []
        for (product, qty), raw in zip(product_lines, raw_products):
            spec = raw.get("discount") if isinstance(raw, dict) else None
            if spec is None and isinstance(raw, dict) and (
                raw.get("discount_mode") or raw.get("discount_value")
            ):
                spec = {
                    "mode": raw.get("discount_mode"),
                    "value": raw.get("discount_value"),
                }
            product_discounts.append(
                _till_discount(spec, product.price * qty)
            )
        gross = sum(
            (amount for _, _, _, _, amount in service_lines), Decimal("0")
        ) + sum(
            (p.price * qty for p, qty in product_lines), Decimal("0")
        )
        line_discount_total = sum(
            (entry[1] for entry in service_discounts.values()), Decimal("0")
        ) + sum(product_discounts, Decimal("0"))
        ticket_spec = payload.get("ticket_discount")
        ticket_amount = _till_discount(ticket_spec, gross)
        if ticket_amount > gross - line_discount_total:
            raise ValueError(
                "discount_amount must not exceed the amount it discounts"
            )
        # The guest's tip (2026-12-01): an amount the desk keys
        # in at the till. Recorded on the sale, charged on top
        # of the ticket through the chosen tender, and passed
        # through to the stylists in payroll — never revenue.
        tip = Decimal("0")
        raw_tip = payload.get("tip")
        if raw_tip not in (None, ""):
            try:
                tip = Decimal(str(raw_tip))
            except (InvalidOperation, TypeError, ValueError):
                raise ValueError("bad tip") from None
            if tip < 0:
                raise ValueError("tip must not be negative")
            tip = tip.quantize(Decimal("0.01"))
    except ValueError as exc:
        return str(exc), None, None
    sale = Sale.objects.create(salon=salon, client=appt.client)
    appt_line_total = Decimal("0")
    for a, key, service_id, description, amount in service_lines:
        membership, discount, membership_part = service_discounts[key]
        if membership_part > 0:
            percent = membership.template.discount_percent
            percent_label = (
                str(int(percent)) if percent == int(percent)
                else str(percent.normalize())
            )
            description = (
                f"{description} (membership −{percent_label}%)"
            )
        SaleItem.objects.create(
            sale=sale,
            kind=SaleItem.Kind.SERVICE,
            service_id=service_id,
            appointment=a,
            performed_by_id=performers[key],
            description=description,
            unit_price=amount,
            quantity=1,
            discount_amount=discount,
        )
        if key == str(appt.pk):
            appt_line_total = amount - discount
    for (product, qty), product_discount in zip(
        product_lines, product_discounts
    ):
        SaleItem.objects.create(
            sale=sale,
            kind=SaleItem.Kind.PRODUCT,
            product=product,
            description=product.name,
            unit_price=product.price,
            quantity=qty,
            discount_amount=product_discount,
        )
    if ticket_spec is not None:
        from checkout.sales import apply_discount

        try:
            apply_discount(sale, ticket_amount)
        except ValueError as exc:
            sale.delete()
            return str(exc), None, None
    if tip > 0:
        from checkout.sales import apply_tip

        try:
            apply_tip(sale, tip)
        except ValueError as exc:
            sale.delete()
            return str(exc), None, None
    # Deposits settle first: the amount still due is the total
    # less what the visit already has on file.
    deposit_applied = min(held_total(visit), sale.total)
    due = sale.total - deposit_applied
    # A gift card settles next, like a deposit: value the salon
    # already holds, applied up to what is still due — never
    # more, so a card can part-pay a visit but never over-tender
    # it. What remains is the chosen tender's charge.
    gift_applied = (
        min(gift_card.balance(), due) if gift_card is not None
        else Decimal("0")
    )
    due -= gift_applied
    # A package session settles this appointment's service line
    # in full — the line's total after any membership discount —
    # as its own tender, like the other held value above. It is
    # capped at what is still due, so held value of two kinds
    # can never over-tender one sale.
    package_applied = (
        min(appt_line_total, due) if bundle is not None else Decimal("0")
    )
    due -= package_applied
    # The tip rides the chosen tender on top of what is still
    # due — held value (deposits, gift cards, packages) settles
    # the ticket's services, never the guest's tip. On the
    # GoDaddy route the keyed amount includes it the same way.
    due += tip
    if method == "godaddy" and due > 0:
        try:
            pending = begin_godaddy_payment(sale, amount=due)
        except ValueError as exc:
            sale.delete()
            return str(exc), None, None
        if gift_applied > 0:
            apply_gift_card(sale, gift_card, gift_applied)
        if package_applied > 0:
            apply_package_session(
                sale, bundle, package_applied, appointment=appt
            )
        if deposit_applied > 0:
            # The ticket awaits only the remainder; the deposits
            # reserve against it and settle with its charge.
            reserve_deposits(sale, visit, deposit_applied)
        return None, sale, pending
    if due > 0:
        provider_cls, method_enum = providers[method]
        result = provider_cls().charge(due, reference=f"sale-{sale.pk}")
        if not result.success:
            sale.delete()
            return "tender failed", None, None
    if deposit_applied > 0:
        apply_deposits(sale, visit, deposit_applied)
    if gift_applied > 0:
        apply_gift_card(sale, gift_card, gift_applied)
    if package_applied > 0:
        apply_package_session(
            sale, bundle, package_applied, appointment=appt
        )
    if due > 0:
        Payment.objects.create(
            sale=sale,
            method=method_enum,
            amount=due,
            status=result.status,
            provider_reference=result.reference,
        )
    sale.status = Sale.Status.COMPLETED
    sale.completed_at = timezone.now()
    sale.save(update_fields=["status", "completed_at"])
    now = timezone.now()
    for a in visit:
        a.status = Appointment.Status.COMPLETED
        a.updated_at = now
        a.save(update_fields=["status", "updated_at"])
    for product, qty in product_lines:
        StockMovement.objects.create(
            product=product,
            kind=StockMovement.Kind.SALE,
            quantity_delta=-qty,
            note=f"Sale #{sale.pk}",
        )
    build_receipt(sale)
    return None, sale, None


@require_POST
def day_book_checkout(request):
    """Checkout for a visit, from its client card."""
    from checkout.receipts import render_receipt_text

    try:
        payload = json.loads(request.body.decode("utf-8"))
        appt_id = int(payload["appointment_id"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    lock_rows = connection.features.has_select_for_update
    # NEDB disables SQL row locks. Its embedded runtime serves all till
    # requests in one process, where the local lock protects slot claims.
    with (transaction.atomic() if lock_rows else _checkout_lock):
        appt = (
            Appointment.objects.select_related("staff_member", "client")
            .filter(pk=appt_id)
            .first()
        )
        if appt is None:
            return JsonResponse(
                {"ok": False, "error": "no such appointment"}, status=404
            )
        error, sale, pending = _do_checkout(appt, payload, lock_rows=lock_rows)
    if error:
        response = {"ok": False, "error": error}
        if pending is not None:
            response.update(sale_id=pending.sale_id, key_in_amount=_price_label(pending.amount),
                            pending=True)
        return JsonResponse(response, status=400)
    from checkout.deposits import deposit_amounts_for_sale
    from checkout.giftcards import gift_card_amount_for_sale
    from checkout.packages import package_amount_for_sale

    applied, reserved = deposit_amounts_for_sale(sale)
    gift_applied = gift_card_amount_for_sale(sale)
    package_applied = package_amount_for_sale(sale)
    if pending is not None:
        # Awaiting GoDaddy: the ticket is recorded, the charge is
        # not. The answer carries the exact amount the desk keys
        # into the GoDaddy Commerce app for Tap to Pay — what is
        # still due after the visit's held deposits, which settle
        # with the charge; the ticket settles itself when the
        # reconciler matches the charge.
        return JsonResponse(
            {
                "ok": True,
                "sale_id": sale.pk,
                "total": str(sale.total),
                "total_label": _price_label(sale.total),
                "subtotal": str(sale.subtotal),
                "discount_total": str(sale.discount_total),
                "discount_total_label": (
                    _price_label(sale.discount_total)
                    if sale.discount_total else ""
                ),
                "tip_amount": str(sale.tip),
                "tip_amount_label": (
                    _price_label(sale.tip) if sale.tip else ""
                ),
                "pending": True,
                "tender": "godaddy",
                "key_in_amount": _price_label(pending.amount),
                "amount_due": str(pending.amount),
                "amount_due_label": _price_label(pending.amount),
                "deposit_held": str(reserved),
                "deposit_held_label": (
                    _price_label(reserved) if reserved else ""
                ),
                "gift_card_applied": str(gift_applied),
                "gift_card_applied_label": (
                    _price_label(gift_applied) if gift_applied else ""
                ),
                "package_applied": str(package_applied),
                "package_applied_label": (
                    _price_label(package_applied) if package_applied else ""
                ),
                "client_email": sale.client.email if sale.client_id else "",
            }
        )
    receipt = getattr(sale, "receipt", None)
    # What the chosen tender actually charged: the ticket net
    # of held value, plus the tip (held value never pays a tip).
    amount_due = (
        sale.total - applied - gift_applied - package_applied + sale.tip
    )
    return JsonResponse(
        {
            "ok": True,
            "sale_id": sale.pk,
            "total": str(sale.total),
            "total_label": _price_label(sale.total),
            "subtotal": str(sale.subtotal),
            "discount_total": str(sale.discount_total),
            "discount_total_label": (
                _price_label(sale.discount_total) if sale.discount_total else ""
            ),
            "deposit_applied": str(applied),
            "deposit_applied_label": (
                _price_label(applied) if applied else ""
            ),
            "gift_card_applied": str(gift_applied),
            "gift_card_applied_label": (
                _price_label(gift_applied) if gift_applied else ""
            ),
            "package_applied": str(package_applied),
            "package_applied_label": (
                _price_label(package_applied) if package_applied else ""
            ),
            "tip_amount": str(sale.tip),
            "tip_amount_label": (
                _price_label(sale.tip) if sale.tip else ""
            ),
            "amount_due": str(amount_due),
            "amount_due_label": _price_label(amount_due),
            "receipt_text": render_receipt_text(receipt) if receipt else "",
            "client_email": sale.client.email if sale.client_id else "",
        }
    )


def day_book_gift_card(request):
    """Gift card lookup for the till: a code, its state, its balance.

    Salon-scoped, like every till read: a code this salon never
    issued is simply not found, so a foreign card can never be
    spent here. The desk sees the balance before checkout
    applies the card — the spend itself is checkout's law
    (:func:`_do_checkout`, through ``checkout.giftcards``).
    """
    from checkout.giftcards import lookup_card

    salon = _first_salon()
    code = (request.GET.get("code") or "").strip()
    if salon is None or not code:
        return JsonResponse(
            {"ok": False, "error": "no gift card code"}, status=400
        )
    card, error = lookup_card(salon, code)
    if error:
        return JsonResponse({"ok": False, "error": error}, status=404)
    balance = card.balance()
    return JsonResponse(
        {
            "ok": True,
            "code": card.code,
            "status": card.status,
            "status_label": card.get_status_display(),
            "balance": str(balance),
            "balance_label": _price_label(balance),
            "recipient_name": card.recipient_name,
        }
    )


def day_book_client_holdings(request):
    """A client's held packages and membership, for the desk.

    Salon-scoped, like every till read: the client's spendable
    bundles (sessions remaining computed from the redemption
    ledger, never stored) and their live membership with its
    discount — what checkout can apply for this guest, visible
    before the desk settles the visit. The spending itself is
    checkout's law (:func:`_do_checkout`, through
    ``checkout.packages``).
    """
    from checkout.packages import active_memberships, spendable_packages
    from clients.models import Client

    salon = _first_salon()
    try:
        client_pk = int(request.GET.get("client_id") or "")
    except ValueError:
        client_pk = None
    client = (
        Client.objects.filter(pk=client_pk, salon=salon).first()
        if salon is not None and client_pk is not None
        else None
    )
    if client is None:
        return JsonResponse(
            {"ok": False, "error": "no such client"}, status=404
        )
    packages = [
        {
            "id": bundle.pk,
            "name": bundle.package.name,
            "service_id": bundle.package.service_id,
            "service_name": bundle.package.service.name,
            "sessions_total": bundle.sessions_total,
            "sessions_remaining": bundle.sessions_remaining(),
            "status": bundle.status,
        }
        for bundle in spendable_packages(client)
    ]
    memberships = [
        {
            "id": membership.pk,
            "name": membership.template.name,
            "discount_percent": str(membership.template.discount_percent),
            "ends_at": membership.ends_at.isoformat(),
        }
        for membership in active_memberships(client)
    ]
    return JsonResponse(
        {
            "ok": True,
            "client_id": client.pk,
            "packages": packages,
            "memberships": memberships,
        }
    )


def day_book_products(request):
    """Till search over the salon's retail shelf: name, brand or
    barcode, with the live stock count for each match."""
    from catalog.models import Product

    salon = _first_salon()
    if salon is None:
        return JsonResponse({"products": []})
    q = (request.GET.get("q") or "").strip()
    qs = Product.objects.filter(salon=salon, active=True).order_by("name")
    if q:
        qs = qs.filter(
            Q(name__icontains=q) | Q(brand_name__icontains=q) | Q(barcode__icontains=q)
        )
    products = [
        {
            "id": p.pk,
            "name": p.name,
            "brand": p.brand_name,
            "price": str(p.price),
            "price_label": _price_label(p.price),
            "stock": p.current_stock,
            "retail": p.product_type == "RETAIL",
        }
        for p in qs[:60]
    ]
    # The till sells from the retail shelf first; other stock
    # stays findable below it rather than hidden.
    products.sort(key=lambda row: (not row["retail"], row["name"]))
    return JsonResponse({"products": products[:12]})


@require_POST
def day_book_note(request):
    """Single-op note write (the batch drain's twin).

    Same law as the apply endpoint's note kind: appointment
    notes stay on the appointment, client notes on the record.
    """
    try:
        payload = json.loads(request.body.decode("utf-8"))
        appt_id = int(payload["appointment_id"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    appt = Appointment.objects.filter(pk=appt_id).first()
    if appt is None:
        return JsonResponse({"ok": False, "error": "no such appointment"}, status=404)
    error = _do_note(appt, payload)
    if error:
        return JsonResponse({"ok": False, "error": error}, status=400)
    return JsonResponse({"ok": True})


def _price_lookup(salon):
    """Every active price row for the salon, plus the Base level.

    One lookup shared by the day book and the client pack, so a
    price can never mean two things in two renderers.
    """
    prices = {
        (p.service_id, p.staff_level_id): p.amount
        for p in ServicePrice.objects.filter(
            active=True, service__category__salon=salon
        )
    }
    base_level = StaffLevel.objects.filter(salon=salon, name="Base").first()
    return prices, (base_level.pk if base_level is not None else None)


def _service_price(service_id, level_id, prices, base_level_id):
    amount = prices.get((service_id, level_id))
    if amount is None and base_level_id is not None:
        amount = prices.get((service_id, base_level_id))
    return amount


def _priced_appointment_services(appt, prices, base_level_id):
    """Yield stable line key, catalog ID, display name, minutes and price."""
    level_id = appt.staff_member.staff_level_id
    extras = appt.additional_services or []
    minutes = (appt.end - appt.start) // datetime.timedelta(minutes=1)
    primary_minutes = extras[0].get("offset_minutes", minutes - sum(line["minutes"] for line in extras)) if extras else minutes
    primary_price = (
        appt.price_override if appt.price_override is not None else
        _service_price(appt.service_id, level_id, prices, base_level_id)
    )
    yield (
        str(appt.pk), appt.service_id,
        appt.service.name if appt.service else appt.service_name,
        primary_minutes, primary_price,
    )
    for position, line in enumerate(extras, start=1):
        service_id = line["service_id"]
        duration = line["minutes"]
        if position == len(extras) and "offset_minutes" in line:
            duration = minutes - line["offset_minutes"]
        yield (
            f"{appt.pk}:{position}", service_id, line["service_name"], duration,
            _service_price(service_id, level_id, prices, base_level_id),
        )


def _amount_for(appt, prices, base_level_id):
    if not appt.additional_services and appt.price_override is not None:
        # The client card set this visit's price: it wins over
        # every book row, everywhere the amount is read.
        return appt.price_override
    if not appt.additional_services:
        return _service_price(appt.service_id, appt.staff_member.staff_level_id, prices, base_level_id)
    amounts = [
        line[4] for line in _priced_appointment_services(appt, prices, base_level_id)
    ]
    return None if None in amounts else sum(amounts, Decimal("0"))

def _first_salon():
    return Salon.objects.order_by("id").first()


# ---- accounts: email + PIN, no passwords (founder, 2026-11-02) ----
#
# KISS by design: email says who you are, the time-clock PIN is
# the key, 2FA comes later. Identity is a StaffMember in the
# session — nothing more. The desk's day book keeps working
# signed-out exactly as the pilot runs today; an account is a
# new door (the stylist's own day, their arrival pings), never
# a lock on the old ones. A signed-in account also names the
# salon: one deployment can hold many salons, and every record
# stays fenced to its own — the fence is the account, not a
# tenancy subsystem.

def current_member(request):
    """The signed-in staff member, or None."""
    pk = request.session.get("staff_member_id")
    if not pk:
        return None
    return StaffMember.objects.filter(pk=pk, active=True).first()


def _establish_sign_in(request, member):
    """The one session write an account sign-in makes.

    Shared by the sign-in page and the in-app sign-in modal, so
    both doors establish exactly the same identity: the member's
    pk in the session, nothing more (see the accounts note above).
    """
    request.session["staff_member_id"] = member.pk


def sign_in(request):
    error = ""
    if request.method == "POST":
        email = (request.POST.get("email") or "").strip()
        pin = (request.POST.get("pin") or "").strip()
        member = (
            StaffMember.objects.filter(
                email__iexact=email, pin=pin, active=True
            )
            .exclude(pin="")
            .first()
            if email and pin
            else None
        )
        if member is not None:
            _establish_sign_in(request, member)
            return redirect("webui:my_day")
        error = "That email and PIN don't match an account — check both and try again."
    return render(request, "webui/signin.html", {"error": error})


@require_POST
def sign_in_pin(request):
    """In-app modal sign-in: the time-clock PIN alone names the
    account (founder, 2026-11-30 — "email is implied and pin is
    unique").

    The salon is the deployment's own, exactly as the time clock
    reads it, and the member is resolved by the clock's own
    _clock_member — PINs are unique per salon, so a match is the
    person. Success establishes the same session the sign-in page
    establishes and answers JSON; the modal dismisses and the page
    refreshes where it stands — no redirect chain to loop. A
    wrong PIN gets the clock's one generic answer; the modal
    never says who exists.
    """
    try:
        payload = json.loads(request.body.decode("utf-8"))
        pin = str(payload["pin"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    member = _clock_member(_first_salon(), pin)
    if member is None:
        return JsonResponse(
            {"ok": False, "error": "That PIN doesn't match anyone on the team."},
            status=400,
        )
    _establish_sign_in(request, member)
    return JsonResponse({"ok": True, "member": member.display_name})


def sign_out(request):
    request.session.pop("staff_member_id", None)
    return redirect("webui:daybook")


def my_day(request):
    """The stylist's own day: arrival pings first, then the book.

    Signed-in only — the account is the door. Unseen arrival
    pings show once at the top and are stamped seen by the
    showing; below them, today's appointments in start order,
    each with its Start service button while the guest is
    checked in. Starting a service is the member's own act on
    their own appointment, through the same transition table
    the desk obeys.
    """
    member = current_member(request)
    if member is None:
        return redirect("webui:sign_in")
    salon = member.salon
    tz = _tz(salon)
    today = timezone.now().astimezone(tz).date()

    if request.method == "POST" and request.POST.get("action") == "start":
        appt = Appointment.objects.filter(
            pk=request.POST.get("appointment"), staff_member=member
        ).first()
        if appt is not None:
            _do_status(appt, Appointment.Status.IN_SERVICE)
        return redirect("webui:my_day")

    unseen = list(
        StaffNotification.objects.filter(
            staff_member=member, seen_at__isnull=True
        )
        .select_related("appointment__client", "appointment__service")
        .order_by("-created_at")
    )
    arrivals = [
        {
            "client": (
                f"{n.appointment.client.first_name} "
                f"{n.appointment.client.last_name}"
            ).strip(),
            "service": appointment_service_label(n.appointment),
            "time": _fmt_time(n.appointment.start.astimezone(tz).time()),
        }
        for n in unseen
    ]
    if unseen:
        StaffNotification.objects.filter(
            pk__in=[n.pk for n in unseen]
        ).update(seen_at=timezone.now())

    day_start = datetime.datetime.combine(today, datetime.time.min, tzinfo=tz)
    day_end = day_start + datetime.timedelta(days=1)
    todays = (
        Appointment.objects.filter(
            staff_member=member, start__gte=day_start, start__lt=day_end
        )
        .select_related("client", "service")
        .order_by("start")
    )
    rows = [
        {
            "pk": a.pk,
            "time": _fmt_time(a.start.astimezone(tz).time()),
            "client": f"{a.client.first_name} {a.client.last_name}".strip(),
            "service": a.service_name or (a.service.name if a.service else ""),
            "status_label": _STATUS_LABELS.get(a.status, a.status),
            "can_start": a.status == Appointment.Status.ARRIVED,
        }
        for a in todays
    ]
    return render(
        request,
        "webui/myday.html",
        {"member": member, "arrivals": arrivals, "rows": rows, "today": today},
    )


def day_book_book_options(request):
    """The booking form's choices: stylists and the service menu."""
    salon = _first_salon()
    if salon is None:
        return JsonResponse({"members": [], "services": [], "today": ""})
    tz = _tz(salon)
    members = list(StaffMember.objects.filter(salon=salon, active=True).order_by("display_name"))
    menu = list(
        Service.objects.filter(category__salon=salon, active=True)
        .select_related("category")
        .order_by("category__sort_order", "category__name", "name")
    )
    service_by_id = {service.pk: service for service in menu}
    level_ids = {member.staff_level_id for member in members if member.staff_level_id}
    durations = {}
    for price in ServicePrice.objects.filter(
        service_id__in=service_by_id, staff_level_id__in=level_ids,
    ):
        durations.setdefault(price.service_id, {})[price.staff_level_id] = sum(
            _desk_booking_phases(service_by_id[price.service_id], price)
        )
    services = [
        {
            "id": s.pk,
            "name": s.name,
            "minutes": sum(_desk_booking_phases(s)),
            "minutes_by_level": durations.get(s.pk, {}),
            "category": s.category.name if s.category_id else "",
        }
        for s in menu
    ]
    return JsonResponse(
        {
            "members": [
                {"id": member.pk, "name": member.display_name, "level_id": member.staff_level_id}
                for member in members
            ],
            "services": services,
            "today": timezone.now().astimezone(tz).date().isoformat(),
        }
    )


def _phone_digit_tier(stored_digits, query_digits):
    """How a stored phone answers a digit query: 0 for the same
    number (bar the leading country 1), 1 for a suffix match
    (the desk typed the tail), 2 for a substring, None for no
    match. Both sides are digit-only by the time this runs, so
    stored punctuation can never hide a number."""
    if not stored_digits or not query_digits:
        return None
    if stored_digits == query_digits or stored_digits == "1" + query_digits:
        return 0
    if stored_digits.endswith(query_digits):
        return 1
    if query_digits in stored_digits:
        return 2
    return None


def _phone_matches(salon, digits):
    """Every client whose phone digits contain the query digits,
    best tier first — the WHOLE book compared digit-to-digit.

    The old funnel narrowed by the query's first three digits
    as a raw substring and compared only the first few hundred
    rows alphabetically; with 2,968 of Mint's phones containing
    "407", a phone search physically could not reach most of
    the book (measured on the real data: 43% of clients
    unreachable by their own number). Phones are few and the
    columns are light — compare them all, and let the tier
    do the narrowing."""
    if len(digits) < 4:
        return []
    scored = []
    rows = (
        Client.objects.filter(salon=salon)
        .exclude(phone__isnull=True)
        .exclude(phone="")
        .values_list("pk", "first_name", "last_name", "phone")
    )
    for pk, first, last, phone in rows:
        stored = "".join(ch for ch in phone if ch.isdigit())
        tier = _phone_digit_tier(stored, digits)
        if tier is not None:
            scored.append(
                (tier, (first or "").lower(), (last or "").lower(), pk)
            )
    scored.sort()
    return [pk for _tier, _first, _last, pk in scored]


def day_book_client_search(request):
    """Find a client for the booking form: first, last, first + last,
    phone, or email — the ways the desk actually looks someone up.

    Ranking is scored, not alphabetical-with-a-cap. The old code
    took any-token matches in name order up to eight, so a common
    token flooded the eight slots with strangers and the real
    client fell past the cut. Now the working set is fetched
    wide — every-token matches and any-token matches and the
    phone leg's digit-compared set — every row is scored by how
    the desk means the query (an exact phone first; then the
    whole query living in the name; a surname prefix; a stray
    email substring last; a nameless record never outranks a
    named one), and only the scored order is cut to eight."""
    salon = _first_salon()
    q = (request.GET.get("q") or "").strip()
    if salon is None or len(q) < 2:
        return JsonResponse({"clients": []})
    qs = Client.objects.filter(salon=salon)
    tokens = [t.lower() for t in q.split()]
    digits = "".join(ch for ch in q if ch.isdigit())

    by_pk = {}
    # The phone leg: a typed number is the strongest signal the
    # desk can give, and its matches lead, best tier first.
    phone_rank = {}
    for rank, pk in enumerate(_phone_matches(salon, digits)):
        phone_rank[pk] = rank
    if phone_rank:
        for c in qs.filter(pk__in=list(phone_rank)):
            by_pk[c.pk] = c

    token_cond = Q()
    for token in tokens:
        token_cond |= (
            Q(first_name__icontains=token)
            | Q(last_name__icontains=token)
            | Q(email__icontains=token)
        )
    # Any-token rows, fetched wide...
    for c in qs.filter(token_cond).order_by("first_name", "last_name")[:300]:
        by_pk.setdefault(c.pk, c)
    # ...and every-token rows with their own fetch, so the exact
    # person survives however many strangers share one token.
    if len(tokens) >= 2:
        exact_qs = qs
        for token in tokens:
            exact_qs = exact_qs.filter(
                Q(first_name__icontains=token)
                | Q(last_name__icontains=token)
                | Q(email__icontains=token)
            )
        for c in exact_qs.order_by("first_name", "last_name")[:300]:
            by_pk.setdefault(c.pk, c)

    def score(c):
        first = (c.first_name or "").lower()
        last = (c.last_name or "").lower()
        email = (c.email or "").lower()
        if c.pk in phone_rank:
            return (0, phone_rank[c.pk], first, last)
        if not first and not last:
            tier = 9  # nameless: a bare email is a last resort
        else:
            in_name = [t for t in tokens if t in first or t in last]
            in_any = [
                t for t in tokens if t in first or t in last or t in email
            ]
            if len(in_name) == len(tokens):
                tier = 1  # the whole query lives in the name itself
            elif len(in_any) == len(tokens):
                tier = 2  # every token accounted for, some via email
            elif any(last.startswith(t) for t in tokens):
                tier = 3  # a surname prefix — the desk's main gesture
            elif any(first.startswith(t) for t in tokens):
                tier = 4
            elif in_name:
                tier = 5
            elif in_any:
                tier = 6
            else:
                tier = 7
        return (tier, 0, first, last)

    rows = sorted(by_pk.values(), key=score)[:8]
    return JsonResponse(
        {
            "clients": [
                {
                    "id": c.pk,
                    "name": f"{c.first_name} {c.last_name}".strip(),
                    "phone": c.phone,
                }
                for c in rows
            ]
        }
    )


def _desk_booking_phases(service, price=None):
    phases = tuple(minutes or 0 for minutes in _phase_durations(service, price))
    return phases if any(phases) else (0, 60, 0, 0)


def _desk_booking_pk(value):
    if type(value) not in (int, str) or not str(value).isdecimal():
        raise ValueError
    pk = int(value)
    if not 0 < pk < 2**63:
        raise ValueError
    return pk


def _desk_service_ids(payload):
    raw_ids = payload.get("service_ids", [payload.get("service_id")])
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValueError
    service_ids = [_desk_booking_pk(value) for value in raw_ids]
    if len(set(service_ids)) != len(service_ids):
        raise ValueError
    if "service_id" in payload and _desk_booking_pk(payload["service_id"]) != service_ids[0]:
        raise ValueError
    return service_ids


def _create_twin(member, service_ids, start, client, first, last, phone):
    """The replay guard for store-born bookings.

    A create play's ack can die with its tab; the durable queue
    then re-sends a birth the node already delivered. An
    appointment for the same stylist, ordered services and start,
    created moments ago for the same client (or for a client
    created moments ago with the same name and phone), IS that
    birth — the drain is answered with the original, never a
    twin. The note ops' replay guard, carried to creates."""
    recent = timezone.now() - datetime.timedelta(minutes=15)
    qs = Appointment.objects.filter(
        staff_member=member, service_id=service_ids[0], start=start,
        created_at__gte=recent,
    )
    if client is None:
        client = Client.objects.filter(
            salon=member.salon, first_name=first, last_name=last,
            phone=phone, created_at__gte=recent,
        ).first()
        if client is None:
            return None
    for candidate in qs.filter(client=client).order_by("-created_at", "-pk"):
        extras = candidate.additional_services or []
        if [candidate.service_id, *(line["service_id"] for line in extras)] == service_ids:
            return candidate
    return None


def _do_create(payload):
    """The desk's booking, created once — shared by the book
    endpoint and the store's drain, so a booking is born under
    one law whichever door it arrives by.

    One appointment holds the ordered service lines for one stylist
    and one client. The selected tier supplies phase lengths and the
    sum sets the booking's end. The book allows desk overlaps.

    Returns (error, appointment, day); error is None on a
    birth. A payload carrying a store `ref` is replay-guarded:
    a twin born moments ago answers instead of a duplicate."""
    if not isinstance(payload, dict):
        return "bad payload", None, None
    try:
        member_id = _desk_booking_pk(payload["staff_member_id"])
        service_ids = _desk_service_ids(payload)
        day = datetime.date.fromisoformat(str(payload["date"]))
        start_time = datetime.datetime.strptime(
            str(payload["time"]), "%H:%M"
        ).time()
    except (ValueError, KeyError, TypeError):
        return "bad payload", None, None
    member = StaffMember.objects.select_related("salon").filter(
        pk=member_id, active=True
    ).first()
    if member is None:
        return "no such stylist", None, None
    salon = member.salon
    service_by_id = {
        service.pk: service for service in Service.objects.filter(
            pk__in=service_ids, category__salon=salon, active=True,
        )
    }
    if len(service_by_id) != len(service_ids):
        return "no such service", None, None
    services = [service_by_id[pk] for pk in service_ids]
    client = None
    if payload.get("client_id"):
        try:
            client = Client.objects.filter(
                pk=_desk_booking_pk(payload["client_id"]), salon=salon
            ).first()
        except (TypeError, ValueError):
            client = None
    new_client = payload.get("new_client") or {}
    if not isinstance(new_client, dict):
        return "bad payload", None, None
    first = str(new_client.get("first_name", "")).strip()
    last = str(new_client.get("last_name", "")).strip()
    phone = str(new_client.get("phone", "")).strip()
    if client is None and not first and not last:
        return "pick a client or enter a new client's name", None, None
    tz = _tz(salon)
    start = datetime.datetime.combine(day, start_time, tzinfo=tz)
    if payload.get("ref"):
        twin = _create_twin(member, service_ids, start, client, first, last, phone)
        if twin is not None:
            return None, twin, day
    prices = {}
    if member.staff_level_id is not None:
        prices = {
            price.service_id: price for price in ServicePrice.objects.filter(
                service_id__in=service_ids, staff_level_id=member.staff_level_id,
            )
        }
    lines = []
    offset = 0
    for service in services:
        phases = _desk_booking_phases(service, prices.get(service.pk))
        lines.append({
            "service_id": service.pk, "service_name": service.name,
            "minutes": sum(phases), "phases": list(phases), "offset_minutes": offset,
        })
        offset += sum(phases)
    try:
        end = start + datetime.timedelta(minutes=sum(line["minutes"] for line in lines))
    except OverflowError:
        return "the selected services are too long", None, None
    if len(lines) > 1 and end.date() != day:
        return "the selected services run past the booking day", None, None
    if client is None:
        client = Client.objects.create(
            salon=salon, first_name=first, last_name=last, phone=phone
        )
    if len(lines) > 1:
        lines[1]["primary_phases"] = lines[0]["phases"]
    primary = services[0]
    appt = Appointment.objects.create(
        client=client,
        staff_member=member,
        service=primary,
        service_name=primary.name,
        additional_services=lines[1:],
        start=start,
        end=end,
        status=Appointment.Status.BOOKED,
    )
    return None, appt, day


@require_POST
def day_book_book(request):
    """Create a booking from the desk — the direct door.

    The day book itself no longer books through here when its
    embedded store is live: the booking is a store play first
    and drains through the apply endpoint's create kind. This
    door remains for pages and tabs without a store, under the
    same creation core."""
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    error, appt, day = _do_create(payload)
    if error:
        status = (
            404 if error in ("no such stylist", "no such service") else 400
        )
        return JsonResponse({"ok": False, "error": error}, status=status)
    salon = appt.staff_member.salon
    return JsonResponse(
        {
            "ok": True,
            "appointment_id": appt.pk,
            "date": day.isoformat(),
            # The created appointment's pack entry rides home with
            # the reply, so the client's embedded store adopts it
            # as a doc at once — the book never re-fetches a pack
            # to learn what it just created.
            "entry": _pack_entry_for(salon, appt, _tz(salon)),
        }
    )


@require_POST
def day_book_break(request):
    """Block off a span of one stylist's day as a break.

    The desk pressed empty space and chose Break: this stylist,
    starting at this time, for this many minutes, paid or unpaid.
    The reply carries everything the book needs to paint the
    break where it stands — the block exists on screen in the
    same breath as the answer, like every write on this desk."""
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    member = StaffMember.objects.filter(
        pk=data.get("staff_member_id"), active=True
    ).first()
    if member is None:
        return JsonResponse(
            {"ok": False, "error": "unknown staff member"}, status=400
        )
    salon = member.salon
    tz = _tz(salon)
    try:
        day = datetime.date.fromisoformat(str(data.get("date", "")))
        hour, minute = (int(p) for p in str(data.get("time", "")).split(":"))
        minutes = int(data.get("minutes"))
    except (TypeError, ValueError):
        return JsonResponse(
            {"ok": False, "error": "bad date, time or length"}, status=400
        )
    if minutes < 5 or minutes > 720:
        return JsonResponse(
            {"ok": False, "error": "a break runs 5 minutes to 12 hours"},
            status=400,
        )
    start = datetime.datetime.combine(
        day, datetime.time(hour, minute), tzinfo=tz
    )
    br = Break.objects.create(
        staff_member=member,
        start=start,
        end=start + datetime.timedelta(minutes=minutes),
        paid=bool(data.get("paid")),
    )
    return JsonResponse(
        {
            "ok": True,
            "break": {
                "id": br.pk,
                "staff_id": member.pk,
                "date": day.isoformat(),
                "start_min": hour * 60 + minute,
                "minutes": minutes,
                "paid": br.paid,
                "label": "Paid break" if br.paid else "Break",
                "time_label": (
                    f"{_fmt_time(start.time())} – "
                    f"{_fmt_time(br.end.astimezone(tz).time())}"
                ),
            },
        }
    )


@require_POST
def day_book_break_remove(request):
    """Take a break back off the book."""
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    br = Break.objects.filter(pk=data.get("break_id")).first()
    if br is None:
        return JsonResponse({"ok": False, "error": "unknown break"}, status=400)
    salon = _first_salon()
    if salon is not None and br.staff_member.salon_id != salon.pk:
        return JsonResponse({"ok": False, "error": "unknown break"}, status=400)
    br.delete()
    return JsonResponse({"ok": True})


def _visit_keys(tiles, client_ids):
    """Visit keys with the day book's own chaining rule: same
    client + stylist, chained while the gap stays within
    VISIT_GAP; the key is the visit's first appointment."""
    visit_of = {}
    grouped = {}
    for tile in tiles:
        grouped.setdefault(
            (client_ids.get(tile["appointment_id"]), tile["_staff_id"]), []
        ).append(tile)
    for group in grouped.values():
        visit, visit_end = [], None
        for tile in group:
            if visit and tile["_start"] > visit_end + VISIT_GAP:
                for member_tile in visit:
                    visit_of[member_tile["appointment_id"]] = visit[0][
                        "appointment_id"
                    ]
                visit, visit_end = [], None
            visit.append(tile)
            visit_end = max(visit_end or tile["_end"], tile["_end"])
        for member_tile in visit:
            visit_of[member_tile["appointment_id"]] = visit[0]["appointment_id"]
    return visit_of


def _tile_entry(tile, tz, visit_of):
    """One pack entry from a day-book tile — the shape the client
    model, the embedded store, and the pack all share."""
    start = tile["_start"].astimezone(tz)
    end = tile["_end"].astimezone(tz)
    return {
        "id": tile["appointment_id"],
        "staff_id": tile["_staff_id"],
        "client": tile["client_name"],
        "service": tile["service_name"],
        "cat": tile["cat_key"],
        "is_new": tile["is_new"],
        "start_min": start.hour * 60 + start.minute,
        "end_min": (end.date() - start.date()).days * 1440 + end.hour * 60 + end.minute,
        "resize_min_minutes": tile["resize_min_minutes"],
        "processing_windows": [[x["offset_minutes"], x["scheduled_minutes"]] for x in tile["segments"] if x["is_process"]],
        "status": tile["status"],
        "sale_state": tile["sale_state"],
        "amount": str(tile["_amount"]) if tile["_amount"] is not None else None,
        "price_label": tile["price_label"],
        "deposit_due": (
            str(tile["_deposit_due"]) if tile["_deposit_due"] else ""
        ),
        "deposit_due_label": (
            _price_label(tile["_deposit_due"]) if tile["_deposit_due"] else ""
        ),
        "time_label": tile["time_label"],
        "visit": visit_of.get(tile["appointment_id"]),
    }


def _day_entry_facts(salon, day, client_ids):
    """The shared facts every pack entry for one day reads,
    computed ONCE for the day's clients — never per appointment.

    Three bounded passes: the day's till-state map (the same
    map the day book's feed builds for its blocks), the set of
    the day's clients who had any appointment before the day
    (the first-visit flag, inverted), and the day's own
    non-cancelled rows grouped by (client, stylist) for the
    visit rule. The per-appointment shape this replaces ran
    each of those scans again for every entry it built — a
    batch drain of bookings, or a busy day described entry by
    entry, paid the full set of table passes per appointment.
    """
    tz = _tz(salon)
    day_start = datetime.datetime.combine(day, datetime.time.min, tzinfo=tz)
    day_end = day_start + datetime.timedelta(days=1)
    client_ids = set(client_ids)
    prior_client_ids = set(
        Appointment.objects.filter(
            client_id__in=client_ids, start__lt=day_start
        ).values_list("client_id", flat=True)
    )
    siblings = {}
    for row in (
        Appointment.objects.filter(
            client_id__in=client_ids,
            start__gte=day_start,
            start__lt=day_end,
        )
        .exclude(status=Appointment.Status.CANCELLED)
        .order_by("start", "pk")
    ):
        siblings.setdefault((row.client_id, row.staff_member_id), []).append(row)
    return {
        "sale_states": sale_states_for_day(salon, day, client_ids),
        "prior_client_ids": prior_client_ids,
        "siblings": siblings,
    }


def _pack_entry_for(salon, appt, tz, *, day_facts=None):
    """The pack entry for ONE appointment, built from the row
    itself — never from a whole day context.

    The booking POST's reply rides on this entry. The first
    version rebuilt the entire day through the context builder
    to describe one block; on the pilot's NEDB that context is
    seconds of queries, and the desk waited all of them inside
    the POST — the ten-second appointment, again, wearing a
    different coat. Every field here is one of the row's own
    lookups: the shared price map for the amount, one existence
    check for the first-visit flag, and the visit rule run
    over the only appointments that can chain with this one
    (same client, same stylist, same day). The store-law test
    pins the result key-for-key against the pack's own entry
    for the same appointment, so the two can never drift.

    ``day_facts`` lets a caller describing several of one
    day's appointments (the apply drain answering for a batch
    of births) hand down the day's shared facts from
    :func:`_day_entry_facts`, computed once, instead of every
    entry paying for its own scans."""
    day = appt.start.astimezone(tz).date()
    prices, base_level_id = _price_lookup(salon)
    amount = _amount_for(appt, prices, base_level_id)
    client = appt.client
    client_name = (
        client.display_name
        if hasattr(client, "display_name")
        else f"{client.first_name} {client.last_name}".strip()
    )
    if day_facts is None:
        day_facts = _day_entry_facts(salon, day, [appt.client_id])
    is_new = appt.client_id not in day_facts["prior_client_ids"]
    siblings = list(
        day_facts["siblings"].get(
            (appt.client_id, appt.staff_member_id), ()
        )
    )
    if all(a.pk != appt.pk for a in siblings):
        # The caller's facts were gathered before this row was
        # born (a batch still draining): the visit rule must
        # see the appointment itself, in its sorted place.
        siblings.append(appt)
        siblings.sort(key=lambda a: (a.start, a.pk))
    mini_tiles = [
        {
            "appointment_id": a.pk,
            "_staff_id": a.staff_member_id,
            "_start": a.start,
            "_end": a.end,
        }
        for a in siblings
    ]
    visit_of = _visit_keys(mini_tiles, {a.pk: a.client_id for a in siblings})
    start = appt.start.astimezone(tz)
    end = appt.end.astimezone(tz)
    category_name = (
        appt.service.category.name
        if appt.service is not None and appt.service.category_id
        else ""
    )
    phase_price = ServicePrice.objects.filter(service_id=appt.service_id, staff_level_id=appt.staff_member.staff_level_id).first() if appt.service_id and appt.staff_member.staff_level_id else None
    segments = _phase_segments(appt, phase_price, start, end)
    return {
        "id": appt.pk,
        "staff_id": appt.staff_member_id,
        "client": client_name,
        "service": appointment_service_label(appt),
        "cat": slugify(category_name) or "misc",
        "is_new": is_new,
        "start_min": start.hour * 60 + start.minute,
        "end_min": (end.date() - start.date()).days * 1440 + end.hour * 60 + end.minute,
        "resize_min_minutes": _resize_minimum(appt),
        "processing_windows": [[x["offset_minutes"], x["scheduled_minutes"]] for x in segments if x["is_process"]],
        "status": appt.status,
        "sale_state": sale_state_from(day_facts["sale_states"], appt),
        "amount": str(amount) if amount is not None else None,
        "price_label": _price_label(amount) if amount is not None else "",
        "deposit_due": (
            str(appt.deposit_due_amount) if appt.deposit_due_amount else ""
        ),
        "deposit_due_label": (
            _price_label(appt.deposit_due_amount)
            if appt.deposit_due_amount
            else ""
        ),
        "time_label": (
            f"{_fmt_time(start.time())} – {_fmt_time(end.time())}"
        ),
        "visit": visit_of.get(appt.pk, appt.pk),
    }


_pack_boot = uuid4().hex


def _pack_core(request):
    # Only an exclusive embedded process can certify the state of this store.
    from opensalon.backends.nedb.embedded import core_for, embedded_enabled
    cfg = connection.settings_dict
    if (request.GET.get("live") == "1" and cfg["ENGINE"] == "opensalon.backends.nedb"
            and embedded_enabled(cfg) and os.environ.get("NEDB_SHARED_OPEN", "").strip() != "1"):
        core = core_for(cfg["NAME"], cfg)
        if callable(getattr(core, "head", None)):
            return core
    return None


def day_book_pack(request):
    """ONE day as a packed asset for the client.

    Mark's ruling, 2026-11-30, replacing the week shape below:
    load one day per load, paginate by date everywhere, never
    load anything the page does not need — the week view is
    not important, the day must work. The pack used to carry
    the whole week (the client held it in memory and reacted
    eagerly, Monday to Sunday built on every load); with the
    full Mint history imported, building seven day contexts
    per load — seven rounds of day scans over the appointments,
    sales and items tables on a scan-priced store — froze the
    day book on the workstation. The pack now carries exactly
    the requested date under the same response shape (``days``
    holds the single day; the stamp/version contract is
    unchanged), and day navigation refetches per day, which is
    the ruling. The pack is a mirror: it can always be thrown
    away and re-fetched, because nedbv2 behind the server
    stays the only durable truth.
    """
    core = _pack_core(request)
    head = core.head() if core is not None else None
    stamp = request.GET.get("stamp")
    requested_day = request.GET.get("date", "")
    if head and stamp and requested_day:
        proof = f"{_pack_boot}/{requested_day}/{head}/{stamp}"
        if request.GET.get("proof") == proof:
            return JsonResponse({"changed": False, "version": stamp})
    salon = _first_salon()
    if salon is None:
        return JsonResponse({"pack": 1, "version": "", "days": {}, "staff": []})
    tz = _tz(salon)
    try:
        anchor = datetime.date.fromisoformat(request.GET.get("date", ""))
    except ValueError:
        anchor = timezone.now().astimezone(tz).date()
    monday = anchor - datetime.timedelta(days=anchor.weekday())
    range_start = datetime.datetime.combine(anchor, datetime.time.min, tzinfo=tz)
    range_end = range_start + datetime.timedelta(days=1)
    # The kit's members are fetched first: filtering the range
    # by their ids (a narrow column predicate) instead of by
    # staff_member__salon (a join) is the difference between a
    # scan and a scan-with-a-join on the wire — and the pack
    # only ever carries these members' appointments anyway.
    members = list(
        StaffMember.objects.filter(salon=salon, active=True)
        .select_related("staff_level")
        .prefetch_related("roster_patterns")
    )
    in_range = day_appointments(members, range_start, range_end)
    # One aggregate pass answers the stamp: how many rows the
    # pack would carry, and the freshest write among them. A
    # write outside the packed day cannot change this pack,
    # so it no longer invalidates it either.
    if stamp and core is None:
        stats = in_range.aggregate(n=Count("id"), m=Max("updated_at"))
        version = _day_pack_version(stats["n"], stats["m"])
        if stamp == version:
            return JsonResponse({"changed": False, "version": version})
    # Pack v2: the day's entries are lifted from the day book's
    # own context builder, so the pack can never disagree with
    # the page about a block, a price, or a visit — same
    # function, same numbers. The day additionally carries its
    # rendered ribbon/intel/agenda facts, which lets the client
    # reconcile in place (update what changed, touch nothing
    # else) instead of rebuilding the page: the
    # sturdy-composition contract.
    import types

    day_appts = load_day_appointments(in_range)
    version = _day_pack_version(
        len(day_appts), max((row.updated_at for row in day_appts), default=None)
    )
    client_ids = {row.pk: row.client_id for row in day_appts}
    day_client_ids = {row.client_id for row in day_appts}
    aggregates = (
        {
            row["client_id"]: row
            for row in Appointment.objects.filter(client_id__in=day_client_ids)
            .values("client_id")
            .annotate(n=Count("id"), first=Min("start"))
        }
        if day_client_ids
        else {}
    )
    kit = {
        "members": members,
        "prices": _price_lookup(salon),
        "aggregates": aggregates,
        "salon": salon,
        "categories": list(
            ServiceCategory.objects.filter(salon=salon, active=True).order_by(
                "sort_order", "name"
            )
        ),
        "day_appts": day_appts,
    }
    ctx = _day_book_context(
        types.SimpleNamespace(GET={"date": anchor.isoformat()}),
        light=True,
        kit=kit,
    )
    tiles = []
    for col in ctx["staff_columns"]:
        for tile in col["blocks"]:
            tile["_staff_id"] = col["member"].pk
            tiles.append(tile)
    tiles.sort(key=lambda t: (t["_start"], t["appointment_id"]))
    visit_of = _visit_keys(tiles, client_ids)
    entries = [_tile_entry(tile, tz, visit_of) for tile in tiles]
    days = {anchor.isoformat(): entries}
    overview, intel, kpi = ctx["overview"], ctx["intel"], ctx["kpi"]
    anchor_extra = {
        "ribbon": {
            "revenue_label": overview["revenue_label"],
            "unpriced": overview["unpriced"],
            "appointments": overview["appointments"],
            "visits": overview["visits"],
            "utilization": overview["utilization"],
            "avg_ticket_label": kpi["avg_ticket_label"],
            "new_clients": kpi["new_clients"],
        },
        "intel": {
            "completed": intel["completed"],
            "remaining": intel["remaining"],
            "top_label": intel["top_label"],
            "next_label": intel["next_label"],
            "next_sub": intel["next_sub"],
        },
        "agenda": ctx["agenda"],
        "agenda_now_index": ctx["agenda_now_index"],
        "now_label": ctx["now_label"],
        "columns": [
            {
                "member": col["member"].pk,
                "visits_count": col["visits_count"],
                "day_total_label": col["day_total_label"],
                "on_duty": col["on_duty"],
            }
            for col in ctx["staff_columns"]
        ],
    }
    staff = [
        {
            "id": m.pk,
            "name": m.display_name,
            "initials": _initials(m.display_name),
            "level": m.staff_level.name if m.staff_level_id else "",
        }
        for m in members
    ]
    return JsonResponse(
        {
            "pack": 2,
            "changed": True,
            "proof": (f"{_pack_boot}/{anchor.isoformat()}/{head}/{version}"
                      if head and core.head() == head else None),
            "version": version,
            "week_of": monday.isoformat(),
            "days": days,
            "staff": staff,
            "anchor": anchor_extra,
        }
    )


def _day_pack_version(count, newest):
    return f"{count}:{newest.isoformat() if newest else ''}"


def _level_rank(level):
    """Price-book column order: Base first, then the named ladder,
    then unassigned price sets, then any raw id a repair has not
    named yet — the page reads like the salon talks."""
    name = level.name or ""
    if name == "Base":
        return (0, "")
    if name.startswith("Unassigned"):
        return (2, name)
    if " " not in name and len(name) >= 16:
        return (3, name)
    return (1, name.lower())


def _level_label(level, seen):
    """The header a level earns on the page: its human name, or —
    for a level still named by a source id (a private key, not a
    public title) — an honest Unassigned label carrying only its
    last four characters. The repair command gives it a real name
    in the data; until then the page never prints the raw id."""
    name = level.name or ""
    if " " not in name and len(name) >= 16:
        label = f"Unassigned ····{name[-4:]}"
    else:
        label = name
    if label in seen:
        seen[label] += 1
        label = f"{label} ({seen[label]})"
    else:
        seen[label] = 1
    return label


def price_book(request):
    salon = Salon.objects.order_by("id").first()
    message = ""
    if request.method == "POST" and salon is not None:
        if request.POST.get("action") == "performers":
            from team.capabilities import set_service_performers

            service = Service.objects.filter(
                pk=request.POST.get("service"), category__salon=salon,
                active=True,
            ).first()
            if service is not None:
                checked = {
                    int(value)
                    for value in request.POST.getlist("performer")
                    if value.isdigit()
                }
                set_service_performers(service, checked)
                message = (
                    f"{service.name}: {len(checked)} of the team "
                    "perform it now."
                )
    levels = list(StaffLevel.objects.filter(salon=salon, active=True)) if salon else []
    levels.sort(key=_level_rank)
    seen_labels = {}
    levels = [
        {"pk": level.pk, "label": _level_label(level, seen_labels)}
        for level in levels
    ]
    categories = []
    members = []
    if salon is not None:
        from team.capabilities import performer_map

        cap_map = performer_map(salon)
        members = list(
            StaffMember.objects.filter(salon=salon, active=True)
        )
        cats = (
            ServiceCategory.objects.filter(salon=salon, active=True)
            .prefetch_related("services__prices")
            .order_by("sort_order", "name")
        )
        for cat in cats:
            rows = []
            for service in cat.services.all():
                if not service.active:
                    continue
                prices = {p.staff_level_id: p for p in service.prices.all() if p.active}
                rows.append(
                    {
                        "service": service,
                        "duration": _duration_label(service.total_minutes),
                        "cells": [prices.get(level["pk"]) for level in levels],
                        "performer_ids": cap_map.get(service.pk, set()),
                    }
                )
            if rows:
                categories.append({"category": cat, "rows": rows})
    context = {
        "nav_key": "pricebook",
        "levels": levels,
        "categories": categories,
        "members": members,
        "message": message,
    }
    return render(request, "webui/pricebook.html", context)


def clients(request):
    salon = Salon.objects.order_by("id").first()
    query = request.GET.get("q", "").strip()
    page = Paginator([], 1).get_page(1)
    total = 0
    if salon is not None:
        qs = (
            Client.objects.filter(salon=salon, active=True)
            .annotate(note_count=Count("notes"))
            .order_by("last_name", "first_name")
        )
        if query:
            # Every token must land somewhere: "Dawn Davalos" is
            # first AND last — no single field holds both. A token
            # may hit first name, last name, email, or phone.
            for token in query.split():
                qs = qs.filter(
                    Q(first_name__icontains=token)
                    | Q(last_name__icontains=token)
                    | Q(email__icontains=token)
                    | Q(phone__icontains=token)
                )
            digits = "".join(ch for ch in query if ch.isdigit())
            if len(digits) >= 4:
                # Digit-to-digit over the whole book — the
                # booking search's rule (_phone_matches). The
                # narrowed funnel this replaces compared only
                # the first few hundred substring candidates
                # and silently lost most of the book.
                phone_pks = _phone_matches(salon, digits)
                if phone_pks:
                    matched = {c.pk for c in qs} | set(phone_pks)
                    qs = (
                        Client.objects.filter(
                            salon=salon, active=True, pk__in=matched
                        )
                        .annotate(note_count=Count("notes"))
                        .order_by("last_name", "first_name")
                    )
        total = qs.count()
        page = Paginator(qs, 30).get_page(request.GET.get("page"))
    context = {"nav_key": "clients", "page": page, "query": query, "total": total}
    return render(request, "webui/clients.html", context)


def team(request):
    """Team & Roster: the week matrix the day book measures against.

    Patterns are the roster. The matrix renders the salon's real
    RosterPattern rows for the current week (via the team app's
    roster-week service); the editor below it adds and removes
    patterns, and every day-book number that depends on the
    roster — utilization, openings, on-duty columns — follows.
    """
    salon = Salon.objects.order_by("id").first()
    message = ""
    if request.method == "POST" and salon is not None:
        action = request.POST.get("action")
        if action == "add":
            member = StaffMember.objects.filter(
                pk=request.POST.get("member"), salon=salon, active=True
            ).first()
            try:
                weekday = int(request.POST.get("weekday", ""))
                start = datetime.datetime.strptime(
                    request.POST.get("start", ""), "%H:%M"
                ).time()
                end = datetime.datetime.strptime(
                    request.POST.get("end", ""), "%H:%M"
                ).time()
            except ValueError:
                member = None
            if member is not None and 0 <= weekday <= 6 and end > start:
                RosterPattern.objects.get_or_create(
                    staff_member=member,
                    weekday=weekday,
                    start_time=start,
                    end_time=end,
                )
                message = "Pattern added — the day book now measures against it."
            else:
                message = "Check the pattern: pick a stylist, a day, and an end after the start."
        elif action == "delete":
            RosterPattern.objects.filter(
                pk=request.POST.get("pattern"), staff_member__salon=salon
            ).delete()
            message = "Pattern removed."
        elif action == "add_member":
            name = (request.POST.get("display_name") or "").strip()
            email = (request.POST.get("email") or "").strip()
            pin = (request.POST.get("pin") or "").strip()
            level = StaffLevel.objects.filter(
                pk=request.POST.get("level"), salon=salon, active=True
            ).first()
            email_holder = (
                StaffMember.objects.filter(email__iexact=email, active=True).first()
                if email
                else None
            )
            pin_holder = (
                StaffMember.objects.filter(salon=salon, pin=pin).first()
                if pin
                else None
            )
            if not name:
                message = "A new stylist needs a name."
            elif email and (
                "@" not in email or "." not in email.rsplit("@", 1)[-1]
            ):
                message = "That doesn't look like an email address."
            elif email_holder is not None:
                message = (
                    f"That email is already {email_holder.display_name}'s — "
                    "an email names one account."
                )
            elif pin and (not pin.isdigit() or not 4 <= len(pin) <= 8):
                message = (
                    "A PIN is 4 to 8 digits — birthdays work well (day and year)."
                )
            elif pin_holder is not None:
                message = (
                    f"That PIN is already {pin_holder.display_name}'s — every "
                    "PIN has to be unique, or the clock can't tell you apart."
                )
            else:
                try:
                    member = StaffMember.objects.create(
                        salon=salon,
                        display_name=name,
                        staff_level=level,
                        email=email,
                        pin=pin,
                    )
                except (IntegrityError, ValidationError):
                    message = (
                        "That couldn't be saved — check the name, email, "
                        "and PIN, then try again."
                    )
                else:
                    message = (
                        f"{member.display_name} is on the team. "
                        + (
                            "They sign in with that email and PIN."
                            if email and pin
                            else "Add their email and PIN below and they can sign in."
                        )
                    )
        elif action == "set_pin":
            member = StaffMember.objects.filter(
                pk=request.POST.get("member"), salon=salon, active=True
            ).first()
            pin = (request.POST.get("pin") or "").strip()
            if member is None:
                message = "Pick a team member first."
            elif pin == "":
                member.pin = ""
                member.save(update_fields=["pin"])
                message = (
                    f"{member.display_name}'s PIN is cleared — they can't use "
                    "the time clock until a new one is set."
                )
            elif not pin.isdigit() or not 4 <= len(pin) <= 8:
                message = "A PIN is 4 to 8 digits — birthdays work well (day and year)."
            else:
                holder = (
                    StaffMember.objects.filter(salon=salon, pin=pin)
                    .exclude(pk=member.pk)
                    .first()
                )
                if holder is not None:
                    message = (
                        f"That PIN is already {holder.display_name}'s — every "
                        "PIN has to be unique, or the clock can't tell you apart."
                    )
                else:
                    member.pin = pin
                    member.save(update_fields=["pin"])
                    message = f"PIN set for {member.display_name}."
        elif action == "set_email":
            member = StaffMember.objects.filter(
                pk=request.POST.get("member"), salon=salon, active=True
            ).first()
            email = (request.POST.get("email") or "").strip()
            if member is None:
                message = "Pick a team member first."
            elif email == "":
                member.email = ""
                member.save(update_fields=["email"])
                message = (
                    f"{member.display_name}'s account email is cleared — "
                    "they can't sign in until one is set."
                )
            elif "@" not in email or "." not in email.rsplit("@", 1)[-1]:
                message = "That doesn't look like an email address."
            else:
                holder = (
                    StaffMember.objects.filter(email__iexact=email, active=True)
                    .exclude(pk=member.pk)
                    .first()
                )
                if holder is not None:
                    message = (
                        f"That email is already {holder.display_name}'s — "
                        "an email names one account."
                    )
                else:
                    member.email = email
                    member.save(update_fields=["email"])
                    message = (
                        f"Account email set for {member.display_name} — "
                        "they sign in with it plus their PIN."
                    )
        elif action == "services":
            from team.capabilities import set_member_services

            member = StaffMember.objects.filter(
                pk=request.POST.get("member"), salon=salon, active=True
            ).first()
            if member is not None:
                checked = {
                    int(value)
                    for value in request.POST.getlist("service")
                    if value.isdigit()
                }
                set_member_services(member, checked)
                message = (
                    f"{member.display_name} now performs "
                    f"{len(checked)} services."
                )
        elif action == "copy_services":
            from team.capabilities import copy_member_services

            member = StaffMember.objects.filter(
                pk=request.POST.get("member"), salon=salon, active=True
            ).first()
            source = (
                StaffMember.objects.filter(
                    pk=request.POST.get("source"), salon=salon, active=True
                )
                .exclude(pk=member.pk if member else None)
                .first()
            )
            if member is not None and source is not None:
                copy_member_services(source, member)
                message = (
                    f"{member.display_name}'s services now mirror "
                    f"{source.display_name}'s."
                )
    rows, patterns, members = [], [], []
    week_label = ""
    if salon is not None:
        tz = _tz(salon)
        today = timezone.now().astimezone(tz).date()
        monday = today - datetime.timedelta(days=today.weekday())
        week = build_roster_week(salon, monday)
        week_label = (
            f"{_fmt_date_label(monday)} – {_fmt_date_label(monday + datetime.timedelta(days=6))}"
        )
        for entry in week.entries:
            cells = []
            for avail in entry.days:
                label = ", ".join(
                    f"{_fmt_time(iv.start.astimezone(tz).time())} – "
                    f"{_fmt_time(iv.end.astimezone(tz).time())}"
                    for iv in avail.intervals
                )
                cells.append(label)
            rows.append(
                {
                    "member": entry.staff_member,
                    "initials": _initials(entry.staff_member.display_name),
                    "level_name": entry.staff_member.staff_level.name
                    if entry.staff_member.staff_level_id
                    else "",
                    "cells": cells,
                    "hours_label": _duration_label(entry.total_minutes)
                    if entry.total_minutes
                    else "—",
                }
            )
        patterns = list(
            RosterPattern.objects.filter(staff_member__salon=salon)
            .select_related("staff_member")
            .order_by("staff_member__display_name", "weekday", "start_time")
        )
        members = list(
            StaffMember.objects.filter(salon=salon, active=True).order_by("display_name")
        )
    member_caps = []
    service_groups = []
    levels = []
    if salon is not None:
        levels = list(StaffLevel.objects.filter(salon=salon, active=True))
        from team.capabilities import performer_map

        cap_map = performer_map(salon)
        by_member = {}
        for service_id, ids in cap_map.items():
            for member_id in ids:
                by_member.setdefault(member_id, set()).add(service_id)
        member_caps = [
            {
                "member": member,
                "service_ids": by_member.get(member.pk, set()),
                "count": len(by_member.get(member.pk, set())),
            }
            for member in members
        ]
        cats = (
            ServiceCategory.objects.filter(salon=salon, active=True)
            .prefetch_related("services")
            .order_by("sort_order", "name")
        )
        for cat in cats:
            services = [s for s in cat.services.all() if s.active]
            if services:
                service_groups.append(
                    {"category": cat, "services": services}
                )
    return render(
        request,
        "webui/roster.html",
        {
            "nav_key": "team",
            "salon": salon,
            "rows": rows,
            "patterns": patterns,
            "members": members,
            "member_caps": member_caps,
            "service_groups": service_groups,
            "levels": levels,
            "weekday_choices": RosterPattern.Weekday.choices,
            "week_label": week_label,
            "message": message,
        },
    )


def _clock_member(salon, pin):
    """The one member a time-clock PIN names, or None.

    PINs are unique per salon among non-blank values, so a match is
    unambiguous. A blank PIN never matches: a member with no PIN set
    cannot use the clock.
    """
    pin = (pin or "").strip()
    if not pin or salon is None:
        return None
    return StaffMember.objects.filter(salon=salon, pin=pin, active=True).first()


def _clock_payload(member, tz):
    latest = member.attendance_records.first()
    clocked_in = (
        latest is not None
        and latest.event_type == AttendanceRecord.EventType.CHECK_IN
    )
    return {
        "ok": True,
        "member": member.display_name,
        "initials": _initials(member.display_name),
        "clocked_in": clocked_in,
        "since": (
            _fmt_time(latest.recorded_at.astimezone(tz).time())
            if clocked_in
            else None
        ),
        "action": "Clock out" if clocked_in else "Clock in",
    }


@require_POST
def clock_status(request):
    """Time clock, step one: a PIN names its owner and reports their
    standing — clocked in (and since when) or clocked out. A wrong
    PIN gets one generic answer; the clock never says who exists."""
    try:
        payload = json.loads(request.body.decode("utf-8"))
        pin = str(payload["pin"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    salon = Salon.objects.order_by("id").first()
    member = _clock_member(salon, pin)
    if member is None:
        return JsonResponse(
            {"ok": False, "error": "That PIN doesn't match anyone on the team."},
            status=400,
        )
    return JsonResponse(_clock_payload(member, _tz(salon)))


@require_POST
def clock_toggle(request):
    """Time clock, step two: record the one event opposite to the
    member's current standing, on the AttendanceRecord event log —
    the same log the rest of the app derives status from."""
    try:
        payload = json.loads(request.body.decode("utf-8"))
        pin = str(payload["pin"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    salon = Salon.objects.order_by("id").first()
    member = _clock_member(salon, pin)
    if member is None:
        return JsonResponse(
            {"ok": False, "error": "That PIN doesn't match anyone on the team."},
            status=400,
        )
    event = (
        AttendanceRecord.EventType.CHECK_OUT
        if member.is_checked_in()
        else AttendanceRecord.EventType.CHECK_IN
    )
    AttendanceRecord.objects.create(staff_member=member, event_type=event)
    result = _clock_payload(member, _tz(salon))
    result["just"] = (
        "in" if event == AttendanceRecord.EventType.CHECK_IN else "out"
    )
    return JsonResponse(result)


def placeholder(request, nav_key, title, lane_note):
    return render(
        request,
        "webui/placeholder.html",
        {"nav_key": nav_key, "title": title, "lane_note": lane_note},
    )


def _due_window():
    """The automations horizon: now through the next 48 hours."""
    now = timezone.now()
    return now, now + datetime.timedelta(hours=48)


def _salon_due(salon, start, end):
    """This salon's due listing — the messaging lane's own
    eligibility law, filtered to the salon the desk is looking
    at (appointments reach their salon through their stylist)."""
    from messaging.due import due_reminders

    return [
        due
        for due in due_reminders(start, end)
        if due.appointment.staff_member.salon_id == salon.pk
    ]


def automations_page(request):
    """Automations — appointment reminders, wired to the real
    messaging backend.

    The policy is the messaging lane's law, shown as it is:
    reminders consider booked/confirmed appointments in the
    next 48 hours; email needs an address and the client's
    email opt-in, SMS needs a phone and the SMS opt-in, and the
    two channels judge independently. Email leaves through the
    salon's own mail settings; SMS goes through whichever
    adapter the deployment configured (the default console
    adapter logs and sends nothing — the page says so when
    that's what's live). Nothing here is a second rulebook:
    the due list is `due_reminders` itself, the send button is
    `send_due_reminders_between` itself, and the history is
    the `ReminderSend` log — rows exist only for sends that
    actually dispatched.
    """
    from django.conf import settings as dj_settings

    from messaging.adapters import get_sms_adapter
    from messaging.models import ReminderSend

    salon = Salon.objects.order_by("id").first()
    ctx = {"salon": salon, "nav_key": "automations"}
    if salon is not None:
        start, end = _due_window()
        due = _salon_due(salon, start, end)
        adapter = get_sms_adapter()
        email_backend = dj_settings.EMAIL_BACKEND.rsplit(".", 1)[-1]
        ctx.update(
            {
                "due": due,
                "due_count": len(due),
                "email_ready": sum(1 for d in due if d.email.eligible),
                "sms_ready": sum(1 for d in due if d.sms.eligible),
                "window_start": start,
                "window_end": end,
                "email_backend": email_backend,
                "email_from": dj_settings.DEFAULT_FROM_EMAIL,
                "email_host_set": bool(getattr(dj_settings, "EMAIL_HOST", "")),
                "sms_adapter": type(adapter).__name__,
                "sms_console": type(adapter).__name__ == "ConsoleSmsAdapter",
                "recent_sends": list(
                    ReminderSend.objects.filter(
                        appointment__staff_member__salon=salon
                    )
                    .select_related("client", "appointment")
                    .order_by("-sent_at", "-id")[:20]
                ),
            }
        )
        try:
            ctx["sent_notice"] = {
                "sent": int(request.GET.get("sent", "")),
                "skipped": int(request.GET.get("skipped", "")),
            }
        except ValueError:
            ctx["sent_notice"] = None
    return render(request, "webui/automations.html", ctx)


def _client_fee_history(client_ids):
    """Per-client history for the fee review queue (NSF-2).

    Real appointment counts only: visits are completed
    appointments, no-shows are appointments marked no-show, and
    late cancels are the client's fee review entries of that
    type (the records that proved a cancellation landed inside
    the policy cutoff). Nothing is estimated or invented.
    """
    from checkout.models import FeeReviewEntry

    history = {
        cid: {"visits": 0, "no_shows": 0, "late_cancels": 0}
        for cid in client_ids
    }
    if not client_ids:
        return history
    for row in (
        Appointment.objects.filter(client_id__in=client_ids)
        .values("client_id")
        .annotate(
            visits=Count("id", filter=Q(status=Appointment.Status.COMPLETED)),
            no_shows=Count("id", filter=Q(status=Appointment.Status.NO_SHOW)),
        )
    ):
        history[row["client_id"]]["visits"] = row["visits"]
        history[row["client_id"]]["no_shows"] = row["no_shows"]
    for row in (
        FeeReviewEntry.objects.filter(
            client_id__in=client_ids,
            fee_type=FeeReviewEntry.FeeType.LATE_CANCEL,
        )
        .values("client_id")
        .annotate(n=Count("id"))
    ):
        history[row["client_id"]]["late_cancels"] = row["n"]
    return history


def fee_review_queue(request):
    """Fee review queue (NSF-2): pending no-show / late-cancel
    fee proposals from NSF-1, each with the client's history
    attached, for a human approve / waive / reduce decision.

    A decision only records itself on the entry (status,
    final_amount, decided_at, decided_by) — it NEVER charges
    anything; no charging code path exists here.
    """
    salon = _first_salon()
    rows = []
    if salon is not None:
        from checkout.models import FeeReviewEntry

        entries = list(
            FeeReviewEntry.objects.filter(
                salon=salon, status=FeeReviewEntry.Status.PENDING
            )
            .select_related("client", "appointment__service",
                            "appointment__staff_member")
            .order_by("-created_at", "-id")
        )
        history = _client_fee_history([e.client_id for e in entries])
        rows = [
            {"entry": e, "history": history.get(e.client_id, {})}
            for e in entries
        ]
    context = {
        "nav_key": "fee_review",
        "salon": salon,
        "rows": rows,
        "notice": request.GET.get("notice", ""),
    }
    return render(request, "webui/fee_review.html", context)


@require_POST
def fee_review_decide(request, entry_id):
    """Record one fee decision: approve, waive, or reduce.

    Mutates only the entry's decision fields. A reduce must be
    a valid amount between zero and the proposed amount;
    anything else leaves the entry pending, undecided.
    """
    from checkout.models import FeeReviewEntry

    salon = _first_salon()
    entry = (
        FeeReviewEntry.objects.filter(
            pk=entry_id, salon=salon, status=FeeReviewEntry.Status.PENDING
        ).first()
        if salon is not None
        else None
    )
    if entry is None:
        return HttpResponseNotFound("No pending fee review entry.")
    action = request.POST.get("action", "")
    if action == "approve":
        entry.status = FeeReviewEntry.Status.APPROVED
        entry.final_amount = entry.proposed_amount
    elif action == "waive":
        entry.status = FeeReviewEntry.Status.WAIVED
        entry.final_amount = Decimal("0.00")
    elif action == "reduce":
        try:
            amount = Decimal(request.POST.get("final_amount", "")).quantize(
                Decimal("0.01"))
        except (InvalidOperation, ValueError):
            return redirect(reverse("webui:fee_review") + "?notice=invalid-amount")
        if amount < 0 or amount > entry.proposed_amount:
            return redirect(reverse("webui:fee_review") + "?notice=invalid-amount")
        entry.status = FeeReviewEntry.Status.REDUCED
        entry.final_amount = amount
    else:
        return redirect(reverse("webui:fee_review") + "?notice=invalid-action")
    member = current_member(request)
    entry.decided_by = member.display_name if member is not None else "Desk"
    entry.decided_at = timezone.now()
    entry.save(update_fields=[
        "status", "final_amount", "decided_by", "decided_at", "updated_at"])
    return redirect(reverse("webui:fee_review") + f"?notice={entry.status}")


def settings_page(request):
    """Settings — the salon's own profile, plus the state of
    the box it runs on.

    The profile is the Salon record itself (name, timezone,
    currency) — the same fields the book, the till and the
    reports read, so editing them here edits everywhere. The
    system card is presence, never secrets: which database
    engine answers, whether a mail host is set, which SMS
    adapter is configured, and how much of the salon's book
    lives here. Deployment choices (hosts, adapters, keys)
    stay in the deployment's environment — this page reports
    them, it does not pretend to set them.
    """
    from django.conf import settings as dj_settings

    from bookings.models import Appointment
    from clients.models import Client
    from messaging.adapters import get_sms_adapter
    from saloncore.models import Service
    from team.models import StaffMember

    salon = Salon.objects.order_by("id").first()
    ctx = {"salon": salon, "nav_key": "settings"}
    if salon is not None:
        engine = dj_settings.DATABASES["default"]["ENGINE"]
        if "nedb" in engine:
            db_label, db_note = "NEDB", "the salon's own node, over pgwire"
        elif "sqlite3" in engine:
            db_label, db_note = "SQLite", "development fallback"
        else:
            db_label, db_note = engine.rsplit(".", 1)[-1], ""
        adapter = get_sms_adapter()
        ctx.update(
            {
                "db_label": db_label,
                "db_note": db_note,
                "email_backend": dj_settings.EMAIL_BACKEND.rsplit(".", 1)[-1],
                "email_from": dj_settings.DEFAULT_FROM_EMAIL,
                "email_host_set": bool(getattr(dj_settings, "EMAIL_HOST", "")),
                "sms_adapter": type(adapter).__name__,
                "staff_count": StaffMember.objects.filter(salon=salon).count(),
                "client_count": Client.objects.filter(salon=salon).count(),
                "service_count": Service.objects.filter(
                    category__salon=salon
                ).count(),
                "appointment_count": Appointment.objects.filter(
                    staff_member__salon=salon
                ).count(),
                "saved": request.GET.get("saved") == "1",
                "error": request.GET.get("error", ""),
                "book_url": request.build_absolute_uri(reverse("webui:book")),
                "book_embed_url": request.build_absolute_uri(
                    reverse("webui:book_embed")
                ),
            }
        )
        ctx["book_embed_snippet"] = (
            f'<iframe src="{ctx["book_embed_url"]}" '
            f'title="Book an appointment — {salon.name}" '
            'width="100%" height="720" style="border:0" '
            "loading=\"lazy\"></iframe>"
        )
        # The deposit an online booking owes, shown as the
        # salon's effective policy — the stored row, or the
        # default (percent, 25%) it runs on until it saves one.
        from checkout.models import DepositPolicy

        deposit_policy = DepositPolicy.for_salon(salon)
        ctx.update(
            {
                "deposit_kind": deposit_policy.kind,
                "deposit_value": deposit_policy.value,
                "deposit_kind_choices": DepositPolicy.Kind.choices,
                "deposit_is_default": deposit_policy.pk is None,
            }
        )
    return render(request, "webui/settings.html", ctx)


BOOKING_WINDOW_DAYS = 14


def _book_services(salon):
    """The public menu: active services with their from-price.

    The from-price is the price book's lowest rung for the
    service — the same "from $X" the salon publishes — and a
    service with no prices simply shows none; the page never
    invents a figure.
    """
    from django.db.models import Min

    from saloncore.models import Service

    services = (
        Service.objects.filter(category__salon=salon, active=True)
        .order_by("category__sort_order", "name")
        .annotate(from_price=Min("prices__amount"))
    )
    return [
        {
            "service": service,
            "from_label": (
                _money_label(service.from_price)
                if service.from_price is not None
                else ""
            ),
            "minutes": service.total_minutes,
        }
        for service in services
    ]


def _book_service_groups(salon):
    """The menu grouped by category, in the book's own order —
    a real salon's menu is a directory, not a scroll."""
    groups = []
    by_category = {}
    for row in _book_services(salon):
        name = row["service"].category.name if row["service"].category_id else ""
        group = by_category.get(name)
        if group is None:
            group = {"name": name, "rows": []}
            by_category[name] = group
            groups.append(group)
        group["rows"].append(row)
    return groups


def _book_availability(salon):
    """The booking page's whole world, in one payload.

    Availability arrives WITH the page and lives in the client:
    for the fourteen-day window, every online-bookable stylist's
    free spans per day (rostered time from `available_slots` —
    the roster resolver's word, breaks and appointments already
    subtracted), each service's length, and the stylists who
    perform it (the capability rule, `team.capabilities`). The
    guest's picks then sort locally — duration-aware, quarter-
    hour grid, past starts dropped — with no fetch per pick.
    The lane's law is unchanged: this picture is an offer, and
    `create_online_booking` re-checks everything at the write.
    """
    from bookings.availability import available_slots
    from saloncore.models import Service
    from team.capabilities import performer_ids
    from team.models import StaffMember

    tz = _tz(salon)
    now = timezone.now().astimezone(tz)
    today = now.date()
    members = list(
        StaffMember.objects.filter(
            salon=salon, active=True, online_bookable=True
        )
    )
    staff = {str(member.pk): member.display_name for member in members}
    services = {}
    service_rows = list(
        Service.objects.filter(category__salon=salon, active=True)
    )
    for service in service_rows:
        ids = performer_ids(salon, service)
        if ids is None:
            ids = set(staff)
        else:
            ids = {str(pk) for pk in ids} & set(staff)
        services[str(service.pk)] = {
            "minutes": service.total_minutes,
            "staff": sorted(int(pk) for pk in ids),
        }
    # The deposit each (service, stylist) pair would record, as
    # labels — the details room names the amount before the
    # guest confirms, from the lane's one arithmetic, so the
    # figure shown is the figure the booking will carry.
    from onlinebooking.services import deposit_dues

    for (service_id, member_id), due in deposit_dues(
        salon, service_rows, members
    ).items():
        services[str(service_id)].setdefault("deposit_labels", {})[
            str(member_id)
        ] = _price_label(due)
    days = []
    free = {}
    for offset in range(BOOKING_WINDOW_DAYS):
        day = today + datetime.timedelta(days=offset)
        days.append(day.isoformat())
        per_member = {}
        for availability in available_slots(salon, day, online_only=True):
            per_member[str(availability.staff_member_id)] = [
                [
                    interval.start.astimezone(tz).strftime("%H:%M"),
                    interval.end.astimezone(tz).strftime("%H:%M"),
                ]
                for interval in availability.intervals
            ]
        free[day.isoformat()] = per_member
    return {
        "today": today.isoformat(),
        "now": now.strftime("%Y-%m-%dT%H:%M"),
        "days": days,
        "staff": staff,
        "services": services,
        "free": free,
    }


def book_page(request, embed=False):
    """Online booking — the salon's public page, its own brand.

    With ``embed=True`` (the ``book_embed`` route) this is the
    hostable twin: the same page and the same flow, framed on
    the salon's own website. The template stays salon-branded
    either way; embed only retargets the confirm/done URLs so
    the whole journey stays inside the frame, and the embed
    wrappers relax framing headers for those routes alone.

    The page is an enclave: one load, and every step of the
    journey is a room already on it — menu, times, details,
    done. The guest moves room to room over the page's edge
    table (show/hide with depth motion, the whiteglove
    pattern); availability rides the page itself (see
    `_book_availability`) and picks sort locally — the only
    fetches left are the confirm (`book_confirm`, JSON mode)
    and, after a "taken" answer, one re-read of the picture.
    The classic no-JS posts still
    land on the same endpoints and redirect as they always
    did; a bounced confirm returns here with `taken` and the
    enclave reopens at the times room with the news.

    The lane's law is unchanged: `bookable_slots` (rostered
    time only, per-staff online toggle respected, breaks and
    appointments excluded) decides what can be offered, and
    `create_online_booking` re-checks everything at the
    write. The salon's name is the brand — no OpenSalon
    furniture anywhere on the page. The client book is never
    exposed: a returning guest is matched silently at confirm
    time, never searched or listed here.
    """
    salon = Salon.objects.order_by("id").first()
    ctx = {"salon": salon, "embed": embed}
    if embed:
        # The framed surface wears the salon's own branding —
        # read through the lane's one branding payload, never
        # field by field here.
        from onlinebooking.branding import salon_branding

        ctx["branding"] = salon_branding(salon)
    if salon is None:
        return render(request, "webui/book.html", ctx)
    tz = _tz(salon)
    today = timezone.now().astimezone(tz).date()
    days = [today + datetime.timedelta(days=i) for i in range(BOOKING_WINDOW_DAYS)]
    resume_service = None
    try:
        from saloncore.models import Service

        resume_service = Service.objects.get(
            pk=int(request.GET.get("service", "")), category__salon=salon,
            active=True,
        ).pk
    except (ValueError, Service.DoesNotExist):
        resume_service = None
    ctx.update(
        {
            "groups": _book_service_groups(salon),
            "days": days,
            "today": today,
            "taken": request.GET.get("taken") == "1",
            "resume_service": resume_service,
            "availability": _book_availability(salon),
        }
    )
    return render(request, "webui/book.html", ctx)


def book_availability(request):
    """The booking page's resident picture, as data: the same
    payload the page itself carries (see `_book_availability`),
    re-served for the one moment the picture can go stale — a
    confirm that answers "taken". The enclave re-reads it once,
    then goes back to sorting locally."""
    salon = Salon.objects.order_by("id").first()
    if salon is None:
        return JsonResponse({"ok": False, "error": "closed"}, status=404)
    return JsonResponse(_book_availability(salon))


@require_POST
def book_confirm(request, embed=False):
    """Take the booking — re-validated at the write, by the lane.

    ``embed=True`` is the hostable twin's confirm: the write is
    this same code path (same re-checks, same lane create);
    only the classic no-JS redirects differ, landing back
    inside the frame (embed page / embed done) instead of the
    hosted page's.

    The slot is re-checked against a fresh `bookable_slots`
    read (fit inside a free interval), the guest is matched
    silently by phone, then email, else created, and
    `create_online_booking` makes the appointment — its
    lifecycle delegate re-checks the toggle, the roster and
    overlaps, so a race or a crafted post cannot land a
    booking the page wouldn't have offered. A refusal returns
    to the time step with a plain "just taken" note — unless
    the slot is taken by this guest's own booking (a double
    tap, a retry after a slow answer), which answers with
    the booking itself: already theirs is not a refusal.
    """
    from django.core.exceptions import ValidationError

    from onlinebooking.services import bookable_slots, create_online_booking
    from saloncore.models import Service
    from team.models import StaffMember

    salon = Salon.objects.order_by("id").first()
    wants_json = request.POST.get("format") == "json"
    book_route = "webui:book_embed" if embed else "webui:book"
    done_route = "webui:book_done_embed" if embed else "webui:book_done"
    if salon is None:
        if wants_json:
            return JsonResponse({"ok": False, "error": "closed"}, status=404)
        return redirect(book_route)
    tz = _tz(salon)
    now = timezone.now().astimezone(tz)
    today = now.date()

    def back_to_times(**extra):
        params = {
            "service": request.POST.get("service", ""),
            "day": request.POST.get("day", ""),
            "staff": request.POST.get("staff", ""),
        }
        params.update(extra)
        query = "&".join(f"{k}={v}" for k, v in params.items() if v)
        return redirect(f"{reverse(book_route)}?{query}")

    def fail(error, message):
        # The enclave's confirm speaks JSON: a refusal is an
        # answer the page turns into a toast and a step back,
        # never a silent nothing — the founder clicked Confirm
        # on a live build and the page said nothing at all.
        if wants_json:
            return JsonResponse({"ok": False, "error": error, "message": message})
        return back_to_times(taken="1")

    try:
        service = Service.objects.get(
            pk=int(request.POST.get("service", "")), category__salon=salon,
            active=True,
        )
        member = StaffMember.objects.get(
            pk=int(request.POST.get("staff", "")), salon=salon
        )
        day = datetime.date.fromisoformat(request.POST.get("day", ""))
        hour, minute = (int(p) for p in request.POST.get("time", "").split(":"))
        start = datetime.datetime.combine(
            day, datetime.time(hour, minute), tzinfo=tz
        )
    except (ValueError, Service.DoesNotExist, StaffMember.DoesNotExist):
        if wants_json:
            return JsonResponse(
                {"ok": False, "error": "invalid",
                 "message": "That booking couldn't be read — pick a time again."}
            )
        return redirect(book_route)
    if day < today or day >= today + datetime.timedelta(
        days=BOOKING_WINDOW_DAYS
    ) or start <= now:
        return fail("taken", "That time was just taken — please pick another.")

    first = request.POST.get("first_name", "").strip()
    last = request.POST.get("last_name", "").strip()
    phone = request.POST.get("phone", "").strip()
    email = request.POST.get("email", "").strip()
    note = request.POST.get("note", "").strip()
    if not first or not phone:
        return fail("details", "Add your name and a mobile number, and we'll book it.")

    def summary():
        return {
            "service": service.name,
            "staff": member.display_name,
            "when": (
                f"{day.strftime('%A, %B')} {day.day} at "
                f"{_fmt_time(start.time())}"
            ),
            "name": f"{first} {last}".strip(),
        }

    def taken_or_already():
        """A taken answer is a refusal only when the slot is
        someone else's. When it is THIS guest's own booking —
        a double tap, a retry after a slow answer — the
        booking stands, and the honest answer is the booking
        itself, not a bounce back to the times."""
        existing = (
            Appointment.objects.filter(
                staff_member=member, service=service, start=start,
                client__salon=salon,
            )
            .exclude(status=Appointment.Status.CANCELLED)
            .exclude(status=Appointment.Status.NO_SHOW)
            .select_related("client")
            .first()
        )
        if existing is not None:
            owner = existing.client
            if (phone and owner.phone == phone) or (
                email
                and owner.email
                and owner.email.lower() == email.lower()
            ):
                request.session["booked_appointment"] = existing.pk
                if wants_json:
                    return JsonResponse(
                        {
                            "ok": True, "already": True,
                            "summary": summary(),
                            "deposit_label": (
                                _price_label(existing.deposit_due_amount)
                                if existing.deposit_due_amount > 0
                                else ""
                            ),
                        }
                    )
                return redirect(done_route)
        return fail("taken", "That time was just taken — please pick another.")

    fits = False
    for availability in bookable_slots(salon, service, day):
        if availability.staff_member.pk != member.pk:
            continue
        length = datetime.timedelta(minutes=service.total_minutes)
        fits = any(
            interval.start <= start and start + length <= interval.end
            for interval in availability.intervals
        )
    if not fits:
        return taken_or_already()

    guest = None
    if phone:
        guest = Client.objects.filter(salon=salon, phone=phone).first()
    if guest is None and email:
        guest = Client.objects.filter(
            salon=salon, email__iexact=email
        ).first()
    if guest is None:
        guest = Client.objects.create(
            salon=salon, first_name=first, last_name=last,
            phone=phone, email=email,
        )
    try:
        appointment = create_online_booking(
            client=guest, staff_member=member, service=service,
            start=start, note=note,
            note_author=f"{first} {last}".strip() or "Online booking",
        )
    except ValidationError:
        return taken_or_already()
    request.session["booked_appointment"] = appointment.pk
    if wants_json:
        return JsonResponse(
            {
                "ok": True,
                "summary": summary(),
                "deposit_label": (
                    _price_label(appointment.deposit_due_amount)
                    if appointment.deposit_due_amount > 0
                    else ""
                ),
            }
        )
    return redirect(done_route)


def book_done(request, embed=False):
    """The confirmation — reached only with a booking in hand."""
    salon = Salon.objects.order_by("id").first()
    appointment = None
    pk = request.session.get("booked_appointment")
    if salon is not None and pk:
        appointment = (
            Appointment.objects.filter(
                pk=pk, staff_member__salon=salon
            )
            .select_related("client", "service", "staff_member")
            .first()
        )
    if appointment is None:
        return redirect("webui:book_embed" if embed else "webui:book")
    ctx = {
        "salon": salon,
        "appointment": appointment,
        "embed": embed,
        "deposit_label": (
            _price_label(appointment.deposit_due_amount)
            if appointment.deposit_due_amount > 0
            else ""
        ),
    }
    if embed:
        from onlinebooking.branding import salon_branding

        ctx["branding"] = salon_branding(salon)
    return render(request, "webui/book_done.html", ctx)


# --- Hostable booking ------------------------------------------------
#
# The same booking page, framed on the salon's own website.
# These wrappers are the ONLY routes in the app that relax
# framing: `xframe_options_exempt` lifts the clickjacking
# middleware's deny header and the CSP below names
# frame-ancestors explicitly, both for the embed routes alone
# — every other page keeps the app's default deny. The views
# themselves are the hosted ones with embed=True; there is no
# second booking path, so a framed booking re-checks and
# commits exactly like a hosted one.


def _frameable(response):
    response["Content-Security-Policy"] = "frame-ancestors *"
    return response


@xframe_options_exempt
def book_page_embed(request):
    """The booking page, chromeless in a frame on the salon's site."""
    return _frameable(book_page(request, embed=True))


@require_POST
@xframe_options_exempt
def book_confirm_embed(request):
    """The embed page's confirm — the same write as book_confirm."""
    return _frameable(book_confirm(request, embed=True))


@xframe_options_exempt
def book_done_embed(request):
    """The embed journey's confirmation, inside the frame."""
    return _frameable(book_done(request, embed=True))


@require_POST
def settings_save(request):
    """Save the salon profile — validated whole, or not at all.

    Name must be non-empty; the timezone must be a real IANA
    zone (the book's every clock reads it); the currency is a
    three-letter code; the deposit policy, when the form
    carries it, must be a real mode with a non-negative value.
    Any failure leaves the record untouched
    and returns the page with the reason — a settings page
    that half-saves is worse than one that refuses.
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    salon = Salon.objects.order_by("id").first()
    if salon is None:
        return redirect("webui:settings")
    name = request.POST.get("name", "").strip()
    tz_name = request.POST.get("timezone", "").strip()
    currency = request.POST.get("currency", "").strip().upper()
    # The deposit policy rides the same form: a mode + a value.
    # Absent fields (a form that predates them) leave the
    # policy untouched; present fields must read whole — a
    # real mode, a non-negative number — or nothing saves.
    from checkout.models import DepositPolicy

    deposit_kind = request.POST.get("deposit_kind")
    deposit_value = None
    error = ""
    if not name or len(name) > 200:
        error = "name"
    else:
        try:
            ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            error = "timezone"
        else:
            if len(currency) != 3 or not currency.isalpha():
                error = "currency"
            elif deposit_kind is not None:
                if deposit_kind not in DepositPolicy.Kind.values:
                    error = "deposit"
                else:
                    try:
                        deposit_value = Decimal(
                            request.POST.get("deposit_value", "").strip()
                        )
                    except (InvalidOperation, ValueError):
                        error = "deposit"
                    else:
                        if (
                            not deposit_value.is_finite()
                            or deposit_value < 0
                        ):
                            error = "deposit"
    if error:
        return redirect(f"{reverse('webui:settings')}?error={error}")
    salon.name = name
    salon.timezone = tz_name
    salon.currency = currency
    salon.turn_rotation_enabled = (
        request.POST.get("turn_rotation_enabled") == "on")
    salon.save(update_fields=[
        "name", "timezone", "currency", "turn_rotation_enabled"])
    if deposit_kind is not None:
        DepositPolicy.objects.update_or_create(
            salon=salon,
            defaults={"kind": deposit_kind, "value": deposit_value},
        )
    return redirect(f"{reverse('webui:settings')}?saved=1")


@require_POST
def automations_send(request):
    """Send the due reminders now — the button is the backend.

    The run is scoped to exactly the listing the page shows
    (the precomputed salon due list is handed to
    `send_due_reminders_between`), then the page reloads with
    the dispatch's own counts: sent and skipped, nothing
    dressed up.
    """
    from messaging.send_due import send_due_reminders_between

    salon = Salon.objects.order_by("id").first()
    if salon is None:
        return redirect("webui:automations")
    start, end = _due_window()
    summary = send_due_reminders_between(
        start, end, due=_salon_due(salon, start, end)
    )
    return redirect(
        f"{reverse('webui:automations')}"
        f"?sent={summary.dispatch.sent}&skipped={summary.dispatch.skipped}"
    )


def _rb_place(member, day, weekly, start, end):
    """One place play under the switch law: ON writes the
    perpetual pattern, OFF rules just this date. A weekly
    place returns the pattern's pk — the roster store chains
    later plays (a move, a removal) onto it by that id."""
    if weekly:
        pat, _created = RosterPattern.objects.get_or_create(
            staff_member=member, weekday=day.weekday(),
            start_time=start, end_time=end,
        )
        return pat.pk
    ShiftOverride.objects.update_or_create(
        staff_member=member, date=day,
        defaults={
            "is_off": False, "start_time": start, "end_time": end,
        },
    )
    return True


def _rb_move(member, day, weekly, pattern_pk, start, end):
    """One move play: a pattern retimed (weekly) or the date's
    override rewritten (instance)."""
    if weekly:
        pat = RosterPattern.objects.filter(
            pk=pattern_pk, staff_member=member
        ).first()
        if pat is None:
            return False
        pat.start_time, pat.end_time = start, end
        pat.save(update_fields=["start_time", "end_time"])
        return pat.pk
    ShiftOverride.objects.update_or_create(
        staff_member=member, date=day,
        defaults={"is_off": False, "start_time": start, "end_time": end},
    )
    return True


def _rb_off(member, day, weekly, pattern_pk):
    """One off play: the pattern deleted (weekly) or the date
    ruled off by an override (instance)."""
    if weekly:
        RosterPattern.objects.filter(
            pk=pattern_pk, staff_member=member
        ).delete()
    else:
        ShiftOverride.objects.update_or_create(
            staff_member=member, date=day,
            defaults={
                "is_off": True, "start_time": None, "end_time": None,
            },
        )
    return True


def _rb_clear(member, day):
    """One clear play: the date's override goes; the pattern
    speaks for the date again."""
    ShiftOverride.objects.filter(staff_member=member, date=day).delete()
    return True


def roster_book(request):
    """The Roster Book — the day book's perpetual controller.

    A day book clone perceived differently: the blocks are HOURS,
    not guests. The manager walks any week — patterns are perpetual,
    they project onto every future week until flipped — and places
    hours with a switch: ON writes the perpetual RosterPattern (every
    week, forever); OFF writes a ShiftOverride that rules just that
    one date. The day book and online booking read the same
    resolution (override first, pattern otherwise), so what is
    flipped here is what both books obey.
    """
    salon = Salon.objects.order_by("id").first()
    tz = _tz(salon) if salon is not None else timezone.get_current_timezone()
    today = timezone.now().astimezone(tz).date()

    if request.method == "POST" and salon is not None:
        try:
            day = datetime.date.fromisoformat(request.POST.get("date", ""))
        except ValueError:
            day = today
        member = StaffMember.objects.filter(
            pk=request.POST.get("member"), salon=salon, active=True
        ).first()
        weekly = request.POST.get("weekly") == "on"
        action = request.POST.get("action")
        if member is not None and action in ("place", "move"):
            try:
                start = datetime.datetime.strptime(
                    request.POST.get("start", ""), "%H:%M"
                ).time()
                end = datetime.datetime.strptime(
                    request.POST.get("end", ""), "%H:%M"
                ).time()
            except ValueError:
                start = end = None
            if start is not None and end > start:
                if action == "place":
                    _rb_place(member, day, weekly, start, end)
                else:
                    _rb_move(
                        member, day, weekly,
                        request.POST.get("pattern"), start, end,
                    )
        elif member is not None and action == "off":
            _rb_off(member, day, weekly, request.POST.get("pattern"))
        elif member is not None and action == "clear":
            _rb_clear(member, day)
        return redirect(f"{reverse('webui:roster')}?date={day.isoformat()}")

    try:
        day = datetime.date.fromisoformat(request.GET.get("date", ""))
    except ValueError:
        day = today
    monday = day - datetime.timedelta(days=day.weekday())
    week = [monday + datetime.timedelta(days=i) for i in range(7)]
    members = (
        list(salon.staff_members.filter(active=True).order_by("display_name"))
        if salon is not None else []
    )
    patterns = {}
    for pat in RosterPattern.objects.filter(
        staff_member__in=members, weekday=day.weekday(), active=True
    ):
        patterns.setdefault(pat.staff_member_id, []).append(pat)
    overrides = {
        o.staff_member_id: o
        for o in ShiftOverride.objects.filter(staff_member__in=members, date=day)
    }
    day_start = datetime.datetime.combine(
        day, datetime.time(DAY_START_HOUR), tzinfo=tz
    )
    day_end = datetime.datetime.combine(day, datetime.time(DAY_END_HOUR), tzinfo=tz)
    hours = [
        {
            "label": _fmt_time(datetime.time(h)),
            "top": _pct(
                datetime.datetime.combine(day, datetime.time(h), tzinfo=tz),
                day_start, day_end,
            ),
        }
        for h in range(DAY_START_HOUR, DAY_END_HOUR)
    ]

    def block(start_t, end_t, source, pattern_id=None):
        sdt = datetime.datetime.combine(day, start_t, tzinfo=tz)
        edt = datetime.datetime.combine(day, end_t, tzinfo=tz)
        top = _pct(sdt, day_start, day_end)
        return {
            "top": top,
            "height": _pct(edt, day_start, day_end) - top,
            "label": f"{_fmt_time(start_t)} – {_fmt_time(end_t)}",
            "source": source,
            "pattern_id": pattern_id,
            "start": start_t.strftime("%H:%M"),
            "end": end_t.strftime("%H:%M"),
        }

    avatar_pairs = [
        ("5eead4", "34d399"), ("c4b5fd", "f0abfc"), ("93c5fd", "818cf8"),
        ("fda4af", "fbbf24"), ("6ee7b7", "2dd4bf"), ("a5b4fc", "38bdf8"),
    ]
    columns = []
    for idx, member in enumerate(members):
        ov = overrides.get(member.pk)
        windows = []
        if ov is not None:
            if not ov.is_off:
                windows.append((ov.start_time, ov.end_time, "instance", None))
        else:
            windows = [
                (p.start_time, p.end_time, "weekly", p.pk)
                for p in patterns.get(member.pk, [])
            ]
        total_minutes = sum(
            int(
                (
                    datetime.datetime.combine(day, e)
                    - datetime.datetime.combine(day, s)
                ).total_seconds()
            )
            // 60
            for s, e, _src, _pid in windows
        )
        av1, av2 = avatar_pairs[idx % len(avatar_pairs)]
        columns.append(
            {
                "member": member,
                "blocks": [
                    block(s, e, src, pid) for s, e, src, pid in windows
                ],
                "is_off": ov is not None and ov.is_off,
                "has_override": ov is not None,
                "initials": _initials(member.display_name),
                "av_style": f"--av1:#{av1};--av2:#{av2}",
                "hours_label": _duration_label(total_minutes)
                if total_minutes
                else "",
            }
        )
    def _mins(t):
        return t.hour * 60 + t.minute if t is not None else None

    # The roster store's hydration seed: the same patterns and
    # overrides this page renders, in minutes — the embedded
    # store takes the book's state from here at boot (HTTP is
    # the recovery), and every gesture after that is a store
    # play that drains to the apply endpoint.
    roster_seed = {
        "date": day.isoformat(),
        "weekday": day.weekday(),
        "patterns": [
            {
                "id": p.pk,
                "member": p.staff_member_id,
                "start_min": _mins(p.start_time),
                "end_min": _mins(p.end_time),
            }
            for member_patterns in patterns.values()
            for p in member_patterns
        ],
        "overrides": {
            str(member_pk): {
                "is_off": o.is_off,
                "start_min": _mins(o.start_time),
                "end_min": _mins(o.end_time),
            }
            for member_pk, o in overrides.items()
        },
        "apply_url": reverse("webui:roster_apply"),
    }
    return render(
        request,
        "webui/roster_book.html",
        {
            "salon": salon,
            "nav_key": "roster",
            "day": day,
            "today": today,
            "week": [
                {"date": d, "current": d == day, "today": d == today}
                for d in week
            ],
            "prev_week": (day - datetime.timedelta(days=7)).isoformat(),
            "next_week": (day + datetime.timedelta(days=7)).isoformat(),
            "hours": hours,
            "columns": columns,
            "roster_seed": roster_seed,
        },
    )


def _rb_apply_one(salon, op):
    """One roster play from the bulk endpoint: validated,
    applied through the same cores the form posts use, and
    answered on its own — a bad play never poisons its batch."""
    if not isinstance(op, dict):
        return {"ok": False, "error": "bad op"}
    member = StaffMember.objects.filter(
        pk=op.get("member"), salon=salon, active=True
    ).first()
    if member is None:
        return {"ok": False, "error": "unknown staff member"}
    try:
        day = datetime.date.fromisoformat(str(op.get("date", "")))
    except ValueError:
        return {"ok": False, "error": "bad date"}
    weekly = bool(op.get("weekly"))
    kind = op.get("kind")
    if kind in ("place", "move"):
        try:
            start = datetime.datetime.strptime(
                str(op.get("start", "")), "%H:%M"
            ).time()
            end = datetime.datetime.strptime(
                str(op.get("end", "")), "%H:%M"
            ).time()
        except ValueError:
            return {"ok": False, "error": "bad times"}
        if end <= start:
            return {"ok": False, "error": "end must follow start"}
        applied = (
            _rb_place(member, day, weekly, start, end)
            if kind == "place"
            else _rb_move(member, day, weekly, op.get("pattern"), start, end)
        )
    elif kind == "off":
        applied = _rb_off(member, day, weekly, op.get("pattern"))
    elif kind == "clear":
        applied = _rb_clear(member, day)
    else:
        return {"ok": False, "error": "unknown kind"}
    if not applied:
        return {"ok": False, "error": "not applied"}
    result = {"ok": True}
    if isinstance(applied, int) and not isinstance(applied, bool):
        # A weekly place/move names its pattern, so the store
        # can chain the next play onto the real id at once.
        result["pattern"] = applied
    return result


@require_POST
def roster_apply(request):
    """Roster plays in bulk — the roster book's drain target,
    sibling to the day book's apply.

    The roster book's gestures will record their plays in the
    embedded store first and drain here on their own schedule,
    exactly as day-book plays drain to /daybook/apply/: this
    endpoint is the node's half of that chain, speaking the
    same per-op results so a rejected play converges the desk
    without taking its batch down with it. The switch law
    rides in every op (`weekly`): ON writes the perpetual
    pattern, OFF rules just the date."""
    salon = _first_salon()
    if salon is None:
        return JsonResponse({"results": []})
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    ops = data.get("ops")
    if not isinstance(ops, list):
        return JsonResponse({"ok": False, "error": "bad payload"}, status=400)
    chain, chain_ok = _chain_echo(data)
    return JsonResponse(
        {
            "results": [_rb_apply_one(salon, op) for op in ops],
            "chain": chain,
            "chain_ok": chain_ok,
        }
    )


def pos(request):
    """Point of Sale — the till's home: today's takings and Cashup.

    The day book settles visits; this page counts the drawer. It
    reads the checkout lane's own law: compute_tender_totals for the
    live day-so-far, run_cashup for the snapshot. A cashup is a
    snapshot, not a lock — closing more than once a day is fine and
    later sales are simply counted by the next one.
    """
    from checkout.cashup import compute_tender_totals, run_cashup
    from checkout.models import Cashup, Payment, Sale

    salon = Salon.objects.order_by("id").first()
    tz = _tz(salon) if salon is not None else timezone.get_current_timezone()
    now = timezone.now().astimezone(tz)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    if request.method == "POST" and salon is not None:
        if request.POST.get("action") == "cashup":
            run_cashup(salon, day_start, timezone.now())
        elif request.POST.get("action") == "gift_card_sale":
            _pos_sell_gift_card(request, salon)
        elif request.POST.get("action") == "package_sale":
            _pos_sell_package(request, salon)
        elif request.POST.get("action") == "membership_sale":
            _pos_sell_membership(request, salon)
        return redirect("webui:pos")

    tender_rows, day_total = [], Decimal("0")
    sales_rows, cashups = [], []
    gift_card_rows = []
    package_rows, membership_rows = [], []
    package_options, membership_options, client_options = [], [], []
    if salon is not None:
        labels = dict(Payment.Method.choices)
        totals = compute_tender_totals(salon, day_start, timezone.now())
        for method, amount in totals.items():
            tender_rows.append(
                {"label": labels.get(method, method), "amount": amount}
            )
            day_total += amount
        sales = (
            Sale.objects.filter(
                salon=salon,
                status=Sale.Status.COMPLETED,
                completed_at__gte=day_start,
            )
            .select_related("client")
            .prefetch_related("items", "payments", "receipt")
            .order_by("-completed_at")
        )
        for sale in sales:
            tender = ", ".join(
                sorted(
                    {
                        labels.get(p.method, p.method)
                        for p in sale.payments.all()
                        if p.status == Payment.Status.COMPLETED
                    }
                )
            )
            receipt = getattr(sale, "receipt", None)
            sales_rows.append(
                {
                    "sale": sale,
                    "when": sale.completed_at.astimezone(tz) if sale.completed_at else None,
                    "client_name": str(sale.client) if sale.client_id else "",
                    "client_email": sale.client.email if sale.client_id else "",
                    "receipt_sent": bool(receipt and receipt.sent_at),
                    "tender": tender,
                    "total": sale.total,
                }
            )
        for cu in Cashup.objects.filter(salon=salon, created_at__gte=day_start):
            breakdown = ", ".join(
                f"{labels.get(m, m)} {_money_label(Decimal(v))}"
                for m, v in cu.tender_totals.items()
            )
            cashups.append(
                {
                    "cashup": cu,
                    "when": cu.created_at.astimezone(tz),
                    "breakdown": breakdown,
                }
            )
        from checkout.models import GiftCard

        for card in salon.gift_cards.all()[:8]:
            gift_card_rows.append(
                {
                    "card": card,
                    "balance": card.balance(),
                    "status_label": card.get_status_display(),
                }
            )
        from checkout.models import ClientMembership, ClientPackage

        package_options = list(
            salon.packages.filter(active=True).select_related("service")
        )
        membership_options = list(
            salon.membership_templates.filter(active=True)
        )
        client_options = list(
            salon.clients.filter(active=True).order_by(
                "last_name", "first_name"
            )
        )
        for bundle in (
            ClientPackage.objects.filter(package__salon=salon)
            .select_related("package", "client")[:8]
        ):
            package_rows.append(
                {
                    "bundle": bundle,
                    "remaining": bundle.sessions_remaining(),
                    "status_label": bundle.get_status_display(),
                }
            )
        for membership in (
            ClientMembership.objects.filter(template__salon=salon)
            .select_related("template", "client")[:8]
        ):
            membership_rows.append(
                {
                    "membership": membership,
                    "status_label": membership.status(),
                }
            )
    return render(
        request,
        "webui/pos.html",
        {
            "salon": salon,
            "nav_key": "pos",
            "today": now.date(),
            "tender_rows": tender_rows,
            "day_total": day_total,
            "sales_rows": sales_rows,
            "cashups": cashups,
            "gift_card_rows": gift_card_rows,
            "package_rows": package_rows,
            "membership_rows": membership_rows,
            "package_options": package_options,
            "membership_options": membership_options,
            "client_options": client_options,
        },
    )


def _pos_sell_gift_card(request, salon):
    """Sell a gift card from the till: a one-line sale, settled
    by the purchaser's tender, issuing an active card.

    The sale is the backend lane's own flow — ``create_sale``,
    :func:`checkout.giftcards.sell_gift_card` for the line, the
    card, and its issue row, then ``complete_sale`` through the
    provider-agnostic tender (cash at the till, or the salon's
    own terminal as an external tender). A malformed amount or
    tender simply sells nothing.
    """
    from checkout.giftcards import sell_gift_card
    from checkout.payments import CashProvider, ExternalTenderProvider
    from checkout.sales import complete_sale, create_sale

    try:
        amount = Decimal(request.POST.get("amount", ""))
    except InvalidOperation:
        return
    providers = {"cash": CashProvider, "external": ExternalTenderProvider}
    provider_cls = providers.get(request.POST.get("tender", "cash"))
    if provider_cls is None or amount <= 0:
        return
    sale = create_sale(salon)
    try:
        sell_gift_card(
            sale,
            amount,
            recipient_name=request.POST.get("recipient", ""),
        )
        complete_sale(sale, provider_cls())
    except ValueError:
        pass  # a guard refused; nothing was settled


def _pos_sell_package(request, salon):
    """Sell a package from the till: a one-line sale, settled
    by the purchaser's tender, holding a bundle for the client.

    The gift-card shape, through :func:`checkout.packages.sell_package`
    for the line and the bundle, then ``complete_sale``. A bad
    package, client, or tender simply sells nothing.
    """
    from checkout.packages import sell_package
    from checkout.payments import CashProvider, ExternalTenderProvider
    from checkout.sales import complete_sale, create_sale
    from clients.models import Client

    providers = {"cash": CashProvider, "external": ExternalTenderProvider}
    provider_cls = providers.get(request.POST.get("tender", "cash"))
    package = salon.packages.filter(
        pk=request.POST.get("package"), active=True
    ).first()
    client = Client.objects.filter(
        pk=request.POST.get("client"), salon=salon, active=True
    ).first()
    if provider_cls is None or package is None or client is None:
        return
    sale = create_sale(salon, client=client)
    try:
        sell_package(sale, package, client)
        complete_sale(sale, provider_cls())
    except ValueError:
        pass  # a guard refused; nothing was settled


def _pos_sell_membership(request, salon):
    """Sell a membership from the till: a one-line sale, settled
    by the purchaser's tender, holding a term for the client.

    The package shape, through
    :func:`checkout.packages.sell_membership`. A bad template,
    client, or tender simply sells nothing.
    """
    from checkout.packages import sell_membership
    from checkout.payments import CashProvider, ExternalTenderProvider
    from checkout.sales import complete_sale, create_sale
    from clients.models import Client

    providers = {"cash": CashProvider, "external": ExternalTenderProvider}
    provider_cls = providers.get(request.POST.get("tender", "cash"))
    template = salon.membership_templates.filter(
        pk=request.POST.get("template"), active=True
    ).first()
    client = Client.objects.filter(
        pk=request.POST.get("client"), salon=salon, active=True
    ).first()
    if provider_cls is None or template is None or client is None:
        return
    sale = create_sale(salon, client=client)
    try:
        sell_membership(sale, template, client)
        complete_sale(sale, provider_cls())
    except ValueError:
        pass  # a guard refused; nothing was settled


def products_page(request):
    """The Shelf — the salon's products, stock, and receiving.

    Reads the catalog lane's own law: search_products to find,
    stock derived from the movement log (one aggregate, never a
    stored counter), adjust_stock for corrections (its negative
    guard is the law). Receiving appends a RECEIVE movement — the
    same movement the importer and the till write. The search box
    is autofocused: a keyboard-wedge scanner types into it like a
    keyboard, so scan-to-find works with no special hardware path.
    """
    from django.db.models import Sum

    from catalog.adjust import adjust_stock
    from catalog.models import Product, StockMovement
    from catalog.search import search_products

    salon = Salon.objects.order_by("id").first()
    if request.method == "POST" and salon is not None:
        product = Product.objects.filter(
            pk=request.POST.get("product"), salon=salon
        ).first()
        if product is not None:
            action = request.POST.get("action")
            if action == "receive":
                try:
                    qty = int(request.POST.get("qty", "1"))
                except ValueError:
                    qty = 0
                if qty > 0:
                    StockMovement.objects.create(
                        product=product,
                        kind=StockMovement.Kind.RECEIVE,
                        quantity_delta=qty,
                        note="Received at the shelf",
                    )
            elif action == "adjust":
                try:
                    delta = int(request.POST.get("delta", "0"))
                except ValueError:
                    delta = 0
                reason = request.POST.get("reason", "").strip()
                if delta != 0 and reason:
                    try:
                        adjust_stock(product, delta, reason)
                    except ValueError:
                        pass  # the guard refused (would go negative)
        return redirect("webui:products")

    query = request.GET.get("q", "").strip()
    rows, total = [], 0
    if salon is not None:
        found = (
            search_products(salon, query)
            if query
            else Product.objects.filter(salon=salon, active=True).order_by("name")
        )
        found = list(found)
        total = len(found)
        page = found[:100]
        stock = {
            row["product_id"]: row["s"]
            for row in StockMovement.objects.filter(product__in=page)
            .values("product_id")
            .annotate(s=Sum("quantity_delta"))
        }
        for product in page:
            qty = stock.get(product.pk, 0)
            rows.append(
                {
                    "product": product,
                    "stock": qty,
                    "flag": "Out" if qty <= 0 else ("Low" if qty <= 2 else ""),
                }
            )
    return render(
        request,
        "webui/products.html",
        {
            "salon": salon,
            "nav_key": "products",
            "query": query,
            "rows": rows,
            "total": total,
            "shown": len(rows),
        },
    )


REPORT_PRESETS = [
    ("today", "Today"),
    ("7d", "Last 7 days"),
    ("30d", "Last 30 days"),
    ("month", "This month"),
    ("lastmonth", "Last month"),
    ("custom", "Custom range"),
]


def _report_range(request, today):
    """Resolve the reports' date range from the query string.

    Presets anchor on the salon's today; ``custom`` reads
    ``start``/``end`` ISO dates and falls back to the last 30
    days when they don't parse. The range is whole local days,
    inclusive at both ends, and capped at a year so a typo can't
    ask the till for a decade.
    """
    preset = request.GET.get("preset", "30d")
    if preset not in dict(REPORT_PRESETS):
        preset = "30d"
    if preset == "today":
        start = end = today
    elif preset == "7d":
        start, end = today - datetime.timedelta(days=6), today
    elif preset == "month":
        start = today.replace(day=1)
        end = today
    elif preset == "lastmonth":
        end = today.replace(day=1) - datetime.timedelta(days=1)
        start = end.replace(day=1)
    elif preset == "custom":
        try:
            start = datetime.date.fromisoformat(request.GET.get("start", ""))
            end = datetime.date.fromisoformat(request.GET.get("end", ""))
        except ValueError:
            start, end = today - datetime.timedelta(days=29), today
    else:  # 30d
        start, end = today - datetime.timedelta(days=29), today
    if end < start:
        start, end = end, start
    if (end - start).days > 365:
        start = end - datetime.timedelta(days=365)
    return start, end, preset


def _insights_report(salon, start, end):
    """Every figure on the Insights page for one date range.

    The accounting reads the checkout lane's own services — the
    same numbers the exports print, never a second arithmetic:
    the date-wise ledger sums ``daily_sales_summary`` day by day
    with ``refund_totals`` laid over it; tenders come from
    ``totals_by_tender``; staff from ``revenue_by_staff``;
    cashups from ``cashup_history``. The audit sections read the
    append-only records themselves: ``PriceChange`` rows and the
    ``ReminderSend`` log. One builder feeds the page and the CSV
    downloads, so the two can never disagree.
    """
    from checkout.cashup_history import cashup_history
    from checkout.models import Payment, Sale
    from checkout.refund_report import refund_totals
    from checkout.summary import daily_sales_summaries
    from checkout.tender_totals import tender_totals
    from insights.services import busiest_days, future_appointments_value
    from insights.staff_revenue import revenue_by_staff
    from messaging.models import ReminderSend
    from saloncore.models import PriceChange

    tz = _tz(salon)
    refunds = refund_totals(salon, start, end)
    ledger = []
    for summary in daily_sales_summaries(salon, start, end):
        day = summary.day
        refunded = refunds.by_day.get(day)
        refund_amount = refunded.total if refunded else Decimal("0")
        ledger.append(
            {
                "day": day,
                "count": summary.sales_count,
                "service": summary.service_total,
                "retail": summary.retail_total,
                "gross": summary.gross_total,
                "refunds": refund_amount,
                "net": summary.gross_total - refund_amount,
            }
        )
    totals = {
        "count": sum(r["count"] for r in ledger),
        "service": sum((r["service"] for r in ledger), Decimal("0")),
        "retail": sum((r["retail"] for r in ledger), Decimal("0")),
        "gross": sum((r["gross"] for r in ledger), Decimal("0")),
        "refunds": sum((r["refunds"] for r in ledger), Decimal("0")),
        "net": sum((r["net"] for r in ledger), Decimal("0")),
    }
    totals["avg_ticket"] = (
        totals["gross"] / totals["count"] if totals["count"] else Decimal("0")
    )

    tenders = tender_totals(start, end, salon)
    method_labels = dict(Payment.Method.choices)
    tender_rows = [
        {
            "method": method,
            "label": method_labels.get(method, method),
            "amount": amount,
        }
        for method, amount in sorted(tenders.by_method.items())
    ]

    staff_rows = [
        {"display_name": r.display_name, "total": r.total}
        for r in revenue_by_staff(salon, start, end)
    ]

    history = cashup_history(salon, start, end)
    cashup_rows = [
        {
            "when": entry.cashup.created_at,
            "period_start": entry.cashup.period_start,
            "period_end": entry.cashup.period_end,
            "total": entry.total,
            "variance": entry.variance,
        }
        for entry in history.entries
    ]

    day_start = datetime.datetime.combine(start, datetime.time.min, tzinfo=tz)
    day_end = datetime.datetime.combine(
        end + datetime.timedelta(days=1), datetime.time.min, tzinfo=tz
    )
    price_changes = list(
        PriceChange.objects.filter(
            service_price__service__category__salon=salon,
            changed_at__gte=day_start,
            changed_at__lt=day_end,
        )
        .select_related(
            "service_price__service", "service_price__staff_level"
        )
        .order_by("-changed_at", "-id")[:100]
    )
    sends = ReminderSend.objects.filter(
        appointment__staff_member__salon=salon,
        sent_at__gte=day_start,
        sent_at__lt=day_end,
    )
    send_counts = {
        row["channel"]: row["n"]
        for row in sends.values("channel").annotate(n=Count("id"))
    }
    send_rows = list(
        sends.select_related("client", "appointment")
        .order_by("-sent_at", "-id")[:20]
    )

    register = list(
        Sale.objects.filter(salon=salon)
        .exclude(status=Sale.Status.VOIDED)
        .filter(
            Q(completed_at__gte=day_start, completed_at__lt=day_end)
            | Q(
                completed_at__isnull=True,
                created_at__gte=day_start,
                created_at__lt=day_end,
            )
        )
        .select_related("client")
        .prefetch_related("items", "payments")
        .order_by("-id")
    )

    future = future_appointments_value(salon)
    busiest = sorted(
        busiest_days(salon, start, end),
        key=lambda b: (-b.count, b.weekday),
    )
    from checkout.giftcards import outstanding_liability
    from insights.ratings import ratings_summary

    return {
        "ledger": ledger,
        "totals": totals,
        "refund_count": refunds.refund_count,
        "gift_card_liability": outstanding_liability(salon),
        "tender_rows": tender_rows,
        "tender_total": tenders.total,
        "tender_count": tenders.count,
        "staff_rows": staff_rows,
        "cashup_rows": cashup_rows,
        "cashup_summary": history.summary,
        "price_changes": price_changes,
        "send_counts": send_counts,
        "send_rows": send_rows,
        "register": register,
        "future": future,
        "busiest": busiest,
        "ratings": ratings_summary(salon),
    }


def insights_page(request):
    """Insights — the salon's reports, date-wise.

    The founder's shape: professional insights AND reports, for
    auditing everything and accounting everything, kept date
    wise. One range drives the whole page: the accounting
    ledger by day, tenders, staff revenue, cashups, and the
    audit trails (price changes, reminder sends, the sales
    register) all read the same window, and each section's CSV
    download prints exactly what the section shows.
    """
    salon = Salon.objects.order_by("id").first()
    ctx = {"salon": salon, "nav_key": "insights"}
    if salon is not None:
        tz = _tz(salon)
        today = timezone.now().astimezone(tz).date()
        start, end, preset = _report_range(request, today)
        report = _insights_report(salon, start, end)
        future = report["future"]
        ctx.update(
            {
                "today": today,
                "range_start": start,
                "range_end": end,
                "preset": preset,
                "presets": REPORT_PRESETS,
                "ledger": [
                    dict(
                        row,
                        service_label=_money_label(row["service"]),
                        retail_label=_money_label(row["retail"]),
                        gross_label=_money_label(row["gross"]),
                        refunds_label=_money_label(row["refunds"]),
                        net_label=_money_label(row["net"]),
                    )
                    for row in reversed(report["ledger"])
                ],
                "totals": report["totals"],
                "total_service_label": _money_label(report["totals"]["service"]),
                "total_retail_label": _money_label(report["totals"]["retail"]),
                "total_gross_label": _money_label(report["totals"]["gross"]),
                "total_refunds_label": _money_label(report["totals"]["refunds"]),
                "total_net_label": _money_label(report["totals"]["net"]),
                "gift_card_liability_label": _money_label(
                    report["gift_card_liability"]
                ),
                "avg_ticket_label": _money_label(report["totals"]["avg_ticket"]),
                "refund_count": report["refund_count"],
                "tender_rows": [
                    dict(row, label_amount=_money_label(row["amount"]))
                    for row in report["tender_rows"]
                ],
                "tender_total_label": _money_label(report["tender_total"]),
                "tender_count": report["tender_count"],
                "staff_rows": [
                    dict(row, total_label=_money_label(row["total"]))
                    for row in report["staff_rows"]
                ],
                "cashup_rows": [
                    dict(
                        row,
                        total_label=_money_label(row["total"]),
                        variance_label=(
                            _money_label(row["variance"])
                            if row["variance"] is not None
                            else "—"
                        ),
                    )
                    for row in report["cashup_rows"]
                ],
                "cashup_count": report["cashup_summary"].count,
                "cashup_total_label": _money_label(report["cashup_summary"].total),
                "price_changes": report["price_changes"],
                "send_counts": report["send_counts"],
                "send_rows": report["send_rows"],
                "register": report["register"][:50],
                "register_count": len(report["register"]),
                "future_total_label": _money_label(future.total),
                "future": future,
                "future_days": [
                    {"day": d.day, "count": d.count,
                     "label": _money_label(d.value)}
                    for d in future.days
                ],
                "busiest": [
                    {
                        "weekday_name": b.weekday_name,
                        "count": b.count,
                        "revenue_label": _money_label(b.revenue),
                    }
                    for b in report["busiest"]
                ],
                "ratings_average_label": (
                    f"{report['ratings'].average} / 5"
                    if report["ratings"].average is not None
                    else None
                ),
                "ratings_count": report["ratings"].rated_count,
                "recent_reviews": [
                    {
                        "rating": r.rating,
                        "review_url": r.review_url,
                        "channel_label": r.channel,
                        "client": r.client,
                        "responded_at": r.responded_at,
                    }
                    for r in report["ratings"].recent
                ],
            }
        )
    return render(request, "webui/insights.html", ctx)


def insights_export(request, kind):
    """CSV twin of one Insights section, same range, same rows.

    The downloads read through the very builder the page uses,
    so a report handed to an accountant is the page's own
    numbers in a spreadsheet's shape — never a second query
    that could drift from what the desk saw.
    """
    import csv
    import io

    from django.http import HttpResponse

    salon = Salon.objects.order_by("id").first()
    if salon is None:
        return redirect("webui:insights")
    tz = _tz(salon)
    today = timezone.now().astimezone(tz).date()
    start, end, _preset = _report_range(request, today)
    report = _insights_report(salon, start, end)
    stamp = f"{start.isoformat()}_{end.isoformat()}"

    def money(value):
        return f"{value:.2f}" if value is not None else ""

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    if kind == "ledger":
        writer.writerow(["date", "sales", "services", "retail", "gross", "refunds", "net"])
        for row in report["ledger"]:
            writer.writerow([
                row["day"].isoformat(), row["count"], money(row["service"]),
                money(row["retail"]), money(row["gross"]),
                money(row["refunds"]), money(row["net"]),
            ])
    elif kind == "tenders":
        writer.writerow(["tender", "amount"])
        for row in report["tender_rows"]:
            writer.writerow([row["label"], money(row["amount"])])
    elif kind == "staff":
        writer.writerow(["staff", "revenue"])
        for row in report["staff_rows"]:
            writer.writerow([row["display_name"], money(row["total"])])
    elif kind == "register":
        writer.writerow(["sale", "when", "client", "status", "items", "total", "tenders"])
        for sale in report["register"]:
            when = sale.completed_at or sale.created_at
            writer.writerow([
                sale.pk,
                when.astimezone(tz).strftime("%Y-%m-%d %H:%M") if when else "",
                str(sale.client) if sale.client_id else "",
                sale.status,
                sale.items.count(),
                money(sale.total),
                ";".join(
                    f"{p.get_method_display()} {money(p.amount)}"
                    for p in sale.payments.all()
                ),
            ])
    elif kind == "prices":
        writer.writerow(["when", "service", "level", "old", "new", "changed_by", "note"])
        for change in report["price_changes"]:
            price = change.service_price
            writer.writerow([
                change.changed_at.astimezone(tz).strftime("%Y-%m-%d %H:%M"),
                str(price.service), str(price.staff_level),
                money(change.old_amount), money(change.new_amount),
                change.changed_by, change.note,
            ])
    elif kind == "cashups":
        writer.writerow(["closed_at", "period_start", "period_end", "total", "variance"])
        for row in report["cashup_rows"]:
            writer.writerow([
                row["when"].astimezone(tz).strftime("%Y-%m-%d %H:%M"),
                row["period_start"].astimezone(tz).strftime("%Y-%m-%d %H:%M"),
                row["period_end"].astimezone(tz).strftime("%Y-%m-%d %H:%M"),
                money(row["total"]), money(row["variance"]),
            ])
    else:
        return redirect("webui:insights")
    response = HttpResponse(buffer.getvalue(), content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="opensalon-{kind}-{stamp}.csv"'
    )
    return response


PAYROLL_PRESETS = [
    ("last_week", "Last week (Mon–Sat)"),
    ("this_week", "This week (Mon–Sat)"),
    ("custom", "Custom range"),
]

_PAYROLL_FLAG_LABELS = {
    "no_tracked_days": "No tracked days",
    "open_session": "Shift still open",
    "revenue_without_tracked_time": "Revenue with no tracked time — review",
}


def _payroll_range(request, today):
    """Resolve the payroll period from the query string.

    Payroll runs on whole Mon–Sat weeks: ``last_week`` is the
    most recent completed Mon–Sat week and ``this_week`` the
    current one. ``custom`` reads ``start``/``end`` ISO dates
    and falls back to last week when they don't parse. Ranges
    are inclusive local dates, capped at a year like the other
    reports.
    """
    preset = request.GET.get("preset", "last_week")
    if preset not in dict(PAYROLL_PRESETS):
        preset = "last_week"
    monday = today - datetime.timedelta(days=today.weekday())
    if preset == "this_week":
        start, end = monday, monday + datetime.timedelta(days=5)
    elif preset == "custom":
        try:
            start = datetime.date.fromisoformat(request.GET.get("start", ""))
            end = datetime.date.fromisoformat(request.GET.get("end", ""))
        except ValueError:
            start = monday - datetime.timedelta(days=7)
            end = monday - datetime.timedelta(days=2)
    else:  # last_week
        start = monday - datetime.timedelta(days=7)
        end = monday - datetime.timedelta(days=2)
    if end < start:
        start, end = end, start
    if (end - start).days > 365:
        start = end - datetime.timedelta(days=365)
    return start, end, preset


def _pct_label(rate):
    return f"{rate * 100:.2f}".rstrip("0").rstrip(".") + "%"


def _payroll_context(request):
    """The payroll run for the requested period, or None salon."""
    from bookings.payroll_report import payroll_report

    salon = _first_salon()
    if salon is None:
        return None, {}
    tz = _tz(salon)
    today = timezone.now().astimezone(tz).date()
    start, end, preset = _payroll_range(request, today)
    report = payroll_report(salon, start, end)
    rows = []
    for row in report.by_staff:
        if row.basis == "commission":
            basis_label = "Commission"
            rate_label = _pct_label(row.commission_rate)
        else:
            basis_label = "Hourly"
            rate_label = f"{_money_label(row.fallback_hourly_rate)}/hr"
        rows.append(
            {
                "name": row.staff_name,
                "days": row.days_worked,
                "daily_goal_label": _money_label(row.daily_service_goal),
                "goal_label": _money_label(row.period_goal) if row.days_worked else "Pending time",
                "revenue_label": _money_label(row.service_revenue),
                "met_label": (
                    "Met" if row.goal_met else
                    "Missed" if row.goal_met is False else "—"
                ),
                "basis_label": basis_label,
                "rate_label": rate_label,
                "time_label": _duration_label(row.paid_work_minutes),
                "pay_label": _money_label(row.pay_amount),
                "tips_label": _money_label(row.tips),
                "due_label": _money_label(row.total_due),
                "flags_label": "; ".join(
                    _PAYROLL_FLAG_LABELS.get(flag, flag) for flag in row.flags
                ),
            }
        )
    ctx = {
        "salon": salon,
        "report": report,
        "rows": rows,
        "range_start": start,
        "range_end": end,
        "preset": preset,
        "presets": PAYROLL_PRESETS,
        "export_query": f"preset=custom&start={start}&end={end}",
        "total_pay_label": _money_label(report.total_pay),
        "total_tips_label": _money_label(report.total_tips),
        "total_due_label": _money_label(report.total_due),
        "total_revenue_label": _money_label(report.total_service_revenue),
        "unattributed_label": _money_label(
            report.unattributed_service_revenue),
        "has_unattributed": report.unattributed_service_revenue > 0,
        "unattributed_tips_label": _money_label(report.unattributed_tips),
        "has_unattributed_tips": report.unattributed_tips > 0,
        "payroll_timezone": tz,
        "credit_staff": StaffMember.objects.filter(salon=salon).order_by("display_name") if report.unresolved_lines else (),
    }
    return salon, ctx


def payroll_page(request):
    """Payroll — the goal-gated pay run for one period.

    Every figure comes from bookings.payroll_report (Mark's
    rule, 2026-11-30): service revenue at or over the period
    goal — daily goal x min(days worked, 4) — pays commission
    at the stylist's own rate; below goal pays the fallback
    hourly rate on paid tracked time instead. Never both.

    Tips are in the run as their own column: each sale's
    recorded tip, split across the stylists who performed its
    services (insights.staff_tips), passed through whole on
    top of the goal-gated pay — never part of the goal test
    or the commission base.
    """
    salon, ctx = _payroll_context(request)
    ctx.update({"salon": salon, "nav_key": "payroll"})
    return render(request, "webui/payroll.html", ctx)


@require_POST
def payroll_assign_credit(request):
    from django.http import HttpResponse
    from bookings.payroll_report import payroll_report
    from checkout.models import SaleItem

    if not request.user.has_perm("checkout.change_saleitem"):
        return HttpResponse("Payroll attribution requires permission to change sale items.", status=403)
    salon = _first_salon()
    if salon is None:
        return redirect("webui:payroll")
    start, end, _ = _payroll_range(request, timezone.now().astimezone(_tz(salon)).date())
    try:
        line_id = int(request.POST["line"])
        member_id = int(request.POST["stylist"])
    except (TypeError, ValueError, KeyError):
        return HttpResponse("Choose a service line and a stylist.", status=400)
    if not StaffMember.objects.filter(pk=member_id, salon=salon).exists():
        return HttpResponse("Choose a stylist from this salon.", status=400)
    report = payroll_report(salon, start, end)
    line = next((line for line in report.unresolved_lines if line.pk == line_id), None)
    if line is None or not SaleItem.objects.filter(
        pk=line_id, performed_by_id=line.performed_by_id, sale_id=line.sale_id,
    ).update(performed_by_id=member_id):
        return HttpResponse("That line is no longer awaiting attribution. Reload Payroll.", status=409)
    return redirect(f"{reverse('webui:payroll')}?preset=custom&start={start}&end={end}")


def payroll_export_csv(request):
    """The payroll run as CSV — the engine's own export
    (bookings.payroll_report_export), so the file can never
    disagree with the page."""
    from django.http import HttpResponse

    from bookings.payroll_report import payroll_report
    from bookings.payroll_report_export import csv_from_report

    salon = _first_salon()
    if salon is None:
        return redirect("webui:payroll")
    tz = _tz(salon)
    today = timezone.now().astimezone(tz).date()
    start, end, _preset = _payroll_range(request, today)
    report = payroll_report(salon, start, end)
    if report.unresolved_lines:
        return HttpResponse("Assign unmatched service lines before exporting payroll.", status=409)
    response = HttpResponse(
        csv_from_report(report),
        content_type="text/csv",
    )
    response["Content-Disposition"] = (
        f'attachment; filename="payroll-{start}-to-{end}.csv"'
    )
    return response


def payroll_export_pdf(request):
    """The payroll run as a printable PDF (reportlab).

    Same engine rows as the page and the CSV. The reportlab
    import is lazy: a box that has not installed the package
    yet gets a plain instruction instead of a broken page.
    """
    import io

    from django.http import HttpResponse

    from bookings.payroll_report import payroll_report

    salon = _first_salon()
    if salon is None:
        return redirect("webui:payroll")
    tz = _tz(salon)
    today = timezone.now().astimezone(tz).date()
    start, end, _preset = _payroll_range(request, today)
    report = payroll_report(salon, start, end)

    if report.unresolved_lines:
        return HttpResponse("Assign unmatched service lines before exporting payroll.", status=409)
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.platypus import (
            Paragraph,
            SimpleDocTemplate,
            Spacer,
            Table,
            TableStyle,
        )
    except ImportError:
        return HttpResponse(
            "PDF export needs the reportlab package on this box: "
            "pip install -r requirements.txt, then restart the server.",
            status=503,
            content_type="text/plain",
        )
    styles = getSampleStyleSheet()
    small = styles["BodyText"]
    small.fontSize = 8.5
    small.leading = 10.5
    header = [
        "Stylist", "Days", "Goals", "Services", "Met?",
        "Basis", "Rate", "Pay", "Tips", "Total due", "Flags",
    ]
    data = [header]
    for row in report.by_staff:
        if row.basis == "commission":
            basis_label = "Commission"
            rate_label = _pct_label(row.commission_rate)
        else:
            basis_label = "Hourly"
            rate_label = f"{_money_label(row.fallback_hourly_rate)}/hr"
        data.append(
            [
                Paragraph(row.staff_name, small),
                str(row.days_worked),
                Paragraph(f"{_money_label(row.daily_service_goal)}/day<br/>"
                          + (f"{_money_label(row.period_goal)} period" if row.days_worked else "Pending time"), small),
                _money_label(row.service_revenue),
                "Met" if row.goal_met else
                "Missed" if row.goal_met is False else "—",
                basis_label,
                rate_label,
                _money_label(row.pay_amount),
                _money_label(row.tips),
                _money_label(row.total_due),
                Paragraph(
                    "; ".join(
                        _PAYROLL_FLAG_LABELS.get(flag, flag)
                        for flag in row.flags
                    ),
                    small,
                ),
            ]
        )
    data.append(
        [
            "Totals", "", "",
            _money_label(report.total_service_revenue),
            "", "", "",
            _money_label(report.total_pay),
            _money_label(report.total_tips),
            _money_label(report.total_due),
            "",
        ]
    )
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=letter,
        leftMargin=0.6 * inch, rightMargin=0.6 * inch,
        topMargin=0.6 * inch, bottomMargin=0.6 * inch,
        title=f"Payroll {start} to {end}",
    )
    table = Table(
        data,
        colWidths=[
            1.3 * inch, 0.35 * inch, 0.75 * inch, 0.75 * inch, 0.4 * inch,
            0.7 * inch, 0.6 * inch, 0.7 * inch, 0.6 * inch, 0.75 * inch,
            0.4 * inch,
        ],
        repeatRows=1,
    )
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f4f1ea")),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cccccc")),
                ("ALIGN", (1, 0), (-2, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    story = [
        Paragraph(f"Payroll — {salon.name}", styles["Title"]),
        Paragraph(f"{start:%B %d, %Y} to {end:%B %d, %Y}", styles["BodyText"]),
        Spacer(1, 0.15 * inch),
        table,
    ]
    if report.unattributed_service_revenue > 0:
        story.append(Spacer(1, 0.12 * inch))
        story.append(
            Paragraph(
                "Unattributed service revenue: "
                f"{_money_label(report.unattributed_service_revenue)} — "
                "completed sales no stylist could be credited for; "
                "not included in anyone's pay.",
                styles["BodyText"],
            )
        )
    story.append(Spacer(1, 0.12 * inch))
    if report.unattributed_tips > 0:
        story.append(Spacer(1, 0.12 * inch))
        story.append(
            Paragraph(
                "Unattributed tips: "
                f"{_money_label(report.unattributed_tips)} — "
                "tips on completed sales no stylist could be "
                "credited for; not included in anyone's pay.",
                styles["BodyText"],
            )
        )
    story.append(Spacer(1, 0.12 * inch))
    story.append(
        Paragraph(
            "Tips pass through whole: each sale's tip is split "
            "across the stylists who performed its services, by "
            "their share of the sale's service credit. Tips are "
            "never part of the goal test or the commission base.",
            styles["BodyText"],
        )
    )
    doc.build(story)
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = (
        f'attachment; filename="payroll-{start}-to-{end}.pdf"'
    )
    return response


def day_book_receipt_email(request):
    """Email a settled sale's receipt to the client.

    The send itself is the checkout lane's law (send_receipt): the
    salon's own mail settings carry it, the recipient defaults to
    the client's email on record, and the receipt records who it
    went to and when. Two callers: the checkout modal (JSON, with an
    optional typed override address) and the POS page's per-sale
    form (plain POST, redirect back).
    """
    from checkout.models import Sale
    from checkout.receipts import build_receipt, send_receipt

    salon = Salon.objects.order_by("id").first()
    web = request.POST.get("web") == "pos"
    if web:
        sale_id = request.POST.get("sale_id")
        email = ""
    else:
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse(
                {"ok": False, "error": "bad payload"}, status=400
            )
        sale_id = payload.get("sale_id")
        email = (payload.get("email") or "").strip()
    sale = (
        Sale.objects.select_related("client")
        .filter(pk=sale_id, salon=salon, status=Sale.Status.COMPLETED)
        .first()
    )
    if sale is None:
        if web:
            return redirect("webui:pos")
        return JsonResponse(
            {"ok": False, "error": "no such sale"}, status=404
        )
    receipt = getattr(sale, "receipt", None) or build_receipt(sale)
    try:
        send_receipt(receipt, email or None)
    except ValueError as exc:
        if web:
            return redirect("webui:pos")
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    except Exception:
        if web:
            return redirect("webui:pos")
        return JsonResponse(
            {"ok": False, "error": "The mail server could not send it."},
            status=502,
        )
    if web:
        return redirect("webui:pos")
    return JsonResponse({"ok": True, "sent_to": receipt.recipient_email})


def _turn_join_choices(salon):
    """The join page's pickers: this salon's services and stylists."""
    services = Service.objects.filter(
        category__salon=salon, active=True
    ).select_related("category")
    staff = StaffMember.objects.filter(salon=salon, active=True)
    return services, staff

def turn_join_page(request):
    """FREE TURN guest join — the public page behind the door QR.

    A walk-in joins the turn queue themselves: name, optional
    phone, a service, optionally a stylist to ask for. The salon's
    name is the brand — no OpenSalon furniture, no account, no
    login. The write lands on the onlinebooking lane's validated
    join (:func:`onlinebooking.turn_join.join_turn_queue`), which
    re-checks every pick against this salon, so a crafted post
    cannot join another salon's queue or name its stylists.
    """
    from onlinebooking.turn_join import TurnJoinError, join_turn_queue

    salon = Salon.objects.order_by("id").first()
    ctx = {"salon": salon, "error": ""}
    if salon is None:
        return render(request, "webui/turn_join.html", ctx)
    services, staff = _turn_join_choices(salon)
    ctx.update({"services": services, "staff": staff})
    if request.method == "POST":
        def picked(model_qs, key):
            try:
                return model_qs.get(pk=int(request.POST.get(key, "")))
            except (ValueError, TypeError, model_qs.model.DoesNotExist):
                return None

        service = picked(services, "service")
        staff_id = request.POST.get("requested_staff", "")
        requested = picked(staff, "requested_staff") if staff_id else None
        if staff_id and requested is None:
            ctx["error"] = "That stylist is not at this salon."
        else:
            try:
                entry = join_turn_queue(
                    salon,
                    guest_name=request.POST.get("guest_name", ""),
                    phone=request.POST.get("phone", ""),
                    service=service,
                    requested_staff=requested,
                )
            except TurnJoinError as exc:
                ctx["error"] = str(exc)
            else:
                request.session["turn_entry"] = entry.pk
                return redirect("webui:turn_join_done")
        ctx.update({
            "guest_name": request.POST.get("guest_name", ""),
            "phone": request.POST.get("phone", ""),
            "service_id": request.POST.get("service", ""),
            "staff_id": staff_id,
        })
    return render(request, "webui/turn_join.html", ctx)

def turn_join_done(request):
    """The join confirmation — reached only with a queue place."""
    from onlinebooking.turn_join import queue_position

    salon = Salon.objects.order_by("id").first()
    entry = None
    pk = request.session.get("turn_entry")
    if salon is not None and pk:
        entry = TurnEntry.objects.filter(pk=pk, salon=salon).first()
    if entry is None:
        return redirect("webui:turn_join")
    position = queue_position(salon, entry)
    if position is None:
        return redirect("webui:turn_join")
    return render(
        request,
        "webui/turn_join_done.html",
        {"salon": salon, "entry": entry, "position": position},
    )


# --- Waitlist join ---------------------------------------------------------
#
# The public twin of the turn join, at the book URL family: a
# guest who couldn't find a slot leaves their name, phone,
# service, an optional preferred stylist, and the date they're
# hoping for. The write lands on bookings.waitlist.join_waitlist,
# which re-checks every pick against this salon. The salon's
# name is the brand — no OpenSalon furniture, no account.


def waitlist_join_page(request):
    """Join the waitlist — the public page behind the book page."""
    from bookings.waitlist import WaitlistError, join_waitlist

    salon = Salon.objects.order_by("id").first()
    ctx = {"salon": salon, "error": ""}
    if salon is None:
        return render(request, "webui/waitlist_join.html", ctx)
    services, staff = _turn_join_choices(salon)
    today = timezone.now().astimezone(_tz(salon)).date()
    ctx.update({"services": services, "staff": staff, "today": today})
    if request.method == "POST":
        def picked(model_qs, key):
            try:
                return model_qs.get(pk=int(request.POST.get(key, "")))
            except (ValueError, TypeError, model_qs.model.DoesNotExist):
                return None

        service = picked(services, "service")
        staff_id = request.POST.get("preferred_staff", "")
        preferred = picked(staff, "preferred_staff") if staff_id else None
        try:
            target_date = datetime.date.fromisoformat(
                request.POST.get("target_date", "")
            )
        except ValueError:
            target_date = None
        if staff_id and preferred is None:
            ctx["error"] = "That stylist is not at this salon."
        else:
            try:
                entry = join_waitlist(
                    salon,
                    guest_name=request.POST.get("guest_name", ""),
                    phone=request.POST.get("phone", ""),
                    service=service,
                    preferred_staff=preferred,
                    target_date=target_date,
                )
            except WaitlistError as exc:
                ctx["error"] = str(exc)
            else:
                request.session["waitlist_entry"] = entry.pk
                return redirect("webui:waitlist_join_done")
        ctx.update({
            "guest_name": request.POST.get("guest_name", ""),
            "phone": request.POST.get("phone", ""),
            "service_id": request.POST.get("service", ""),
            "staff_id": staff_id,
            "target_date": request.POST.get("target_date", ""),
        })
    return render(request, "webui/waitlist_join.html", ctx)


def waitlist_join_done(request):
    """The join confirmation — reached only with a waitlist place."""
    salon = Salon.objects.order_by("id").first()
    entry = None
    pk = request.session.get("waitlist_entry")
    if salon is not None and pk:
        entry = WaitlistEntry.objects.filter(pk=pk, salon=salon).first()
    if entry is None:
        return redirect("webui:waitlist_join")
    return render(
        request,
        "webui/waitlist_join_done.html",
        {"salon": salon, "entry": entry},
    )
