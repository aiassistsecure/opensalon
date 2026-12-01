"""Day book data feed: per-staff appointment blocks for one day.

Pure service module — no views, no templates, no UI. This is the
view-context contract the (separate) webui track consumes to render
the day book; everything here is derived from real querysets, and
nothing new is stored (one source of truth: ``Appointment`` for
blocks, ``RosterPattern`` via :mod:`bookings.availability` for
non-available intervals).

Context shape
-------------
``blocks_for_day(salon, day)`` returns a list of ``StaffDayColumn``,
one per active staff member of the salon, ordered by staff display
name (``StaffMember``'s default ordering)::

    StaffDayColumn(
        staff_member,        # team.StaffMember instance
        staff_member_id,     # its pk (convenience for templates)
        display_name,        # staff_member.display_name
        online_bookable,     # per-staff online-booking toggle
        blocks=(             # AppointmentBlock, ordered by start
            AppointmentBlock(
                appointment_id,        # Appointment pk
                staff_member_id,
                client_display_name,   # str(client): "First Last"
                service_name,          # Service.name, else the
                                       # appointment's service_name snapshot
                service_category_name, # ServiceCategory.name, "" if no service
                start, end,            # aware datetimes, as stored
                status,                # Appointment.status value
                sale_state,            # till state: "" (no sale),
                                       # "open" (at checkout), or
                                       # "finalized" (sale settled)
            ),
            ...
        ),
    )

Cancelled appointments are not blocks: they do not occupy the book
(the same rule :mod:`bookings.availability` applies). Every other
status is included, with ``status`` carried through so the UI can
style e.g. arrived / in-service / no-show differently.

``sale_state`` is the block's till story, read off the checkout
app's sales for the same client on the same day (a sale carries
no appointment link; its service lines name the visit's services,
which is the join the till itself wrote). A visit whose sale is
still open is AT CHECKOUT (``"open"``); once the sale completes
the visit is FINALIZED (``"finalized"``) — the money has spoken,
whatever the appointment's own status says (a deferred tender
settles the sale without moving the appointment). Voided sales
speak for nothing.

``breaks_for_day(salon, day)`` returns a list of ``StaffBreaks``
(see its docstring) in the same staff order, and
``daybook_context(salon, day)`` combines both into the plain dict
the day book view hands to its template::

    {"salon": salon, "day": date,
     "columns": [{"staff_member": ..., "staff_member_id": ...,
                  "display_name": ..., "online_bookable": ...,
                  "blocks": [AppointmentBlock, ...],
                  "breaks": [BreakInterval, ...]}, ...]}
"""
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from bookings.availability import _tz, available_slots
from bookings.models import Appointment
from team.models import StaffMember


@dataclass(frozen=True)
class AppointmentBlock:
    appointment_id: int
    staff_member_id: int
    client_display_name: str
    service_name: str
    service_category_name: str
    start: datetime
    end: datetime
    status: str
    sale_state: str = ""
    # DF-2 advisory patch-test flag (bookings.patch_test): True
    # when the service requires a patch test and the client has
    # none current on the day; reason is "missing"/"expired"/"".
    patch_test_flag: bool = False
    patch_test_reason: str = ""
    patch_test_label: str = ""


@dataclass(frozen=True)
class StaffDayColumn:
    staff_member: StaffMember
    online_bookable: bool
    blocks: tuple

    @property
    def staff_member_id(self):
        return self.staff_member.pk

    @property
    def display_name(self):
        return self.staff_member.display_name


@dataclass(frozen=True)
class BreakInterval:
    start: datetime
    end: datetime

    @property
    def minutes(self):
        return (self.end - self.start) // timedelta(minutes=1)


@dataclass(frozen=True)
class StaffBreaks:
    staff_member: StaffMember
    intervals: tuple

    @property
    def staff_member_id(self):
        return self.staff_member.pk


def _day_bounds(salon, day):
    tz = _tz(salon)
    if isinstance(day, datetime):
        day = day.astimezone(tz).date() if day.tzinfo else day.date()
    start = datetime.combine(day, time.min, tzinfo=tz)
    return day, start, start + timedelta(days=1)


# Till states a block can carry, weakest to strongest: a
# finalized sale outranks an open one when both name the line.
_SALE_STATE_RANK = {"open": 1, "finalized": 2}


def _sale_states(salon, day_start, day_end, client_ids):
    """Till states for one day, keyed for appointment lookup.

    Reads the salon's non-voided sales opened inside the day
    bounds for the day's clients, and maps each service line to
    ``"finalized"`` (its sale completed) or ``"open"`` (still at
    the till). Lines key two ways — by service id, and by the
    line's description (the service-name snapshot) — because an
    appointment whose service is gone from the book still names
    its service by snapshot. The checkout import is lazy:
    checkout sits above bookings in the layering.

    The read is two bounded passes, never a per-sale walk: the
    day's sales in one query, then their SERVICE lines in one
    query keyed by those sale ids. A prefetch of the sales'
    items used to stand here; on a scan-priced store the
    prefetch sweeps the items table for every kind of line,
    products included, when only service lines can speak for a
    visit — the day's items pass now asks for exactly the rows
    the map reads.
    """
    from checkout.models import Sale, SaleItem

    states = {}
    if not client_ids:
        return states
    sales = list(
        Sale.objects.filter(
            salon=salon,
            client_id__in=client_ids,
            created_at__gte=day_start,
            created_at__lt=day_end,
        )
        .exclude(status=Sale.Status.VOIDED)
        .order_by()
        .values("id", "client_id", "status")
    )
    if not sales:
        return states
    sale_by_id = {row["id"]: row for row in sales}
    items = SaleItem.objects.filter(
        sale_id__in=sale_by_id, kind=SaleItem.Kind.SERVICE
    ).order_by().values("sale_id", "appointment_id", "service_id", "description")
    for item in items:
        sale = sale_by_id[item["sale_id"]]
        state = (
            "finalized" if sale["status"] == Sale.Status.COMPLETED else "open"
        )
        keys = []
        if item["appointment_id"] is not None:
            keys.append(("appointment", item["appointment_id"]))
        else:
            if item["service_id"] is not None:
                keys.append((sale["client_id"], item["service_id"]))
            if item["description"]:
                keys.append((sale["client_id"], "name:" + item["description"]))
        for key in keys:
            if _SALE_STATE_RANK[state] > _SALE_STATE_RANK.get(
                states.get(key), 0
            ):
                states[key] = state
    return states


def appointment_service_label(appointment):
    primary = appointment.service.name if appointment.service else appointment.service_name
    names = [primary] + [
        line["service_name"] for line in appointment.additional_services or []
    ]
    return " + ".join(filter(None, names))


def _state_for(states, appt):
    """One appointment's till state from a :func:`_sale_states` map."""
    found = ""
    keys = [("appointment", appt.pk)]
    if appt.service_id is not None:
        keys.append((appt.client_id, appt.service_id))
    name = appt.service.name if appt.service else appt.service_name
    if name:
        keys.append((appt.client_id, "name:" + name))
    for key in keys:
        state = states.get(key, "")
        if _SALE_STATE_RANK.get(state, 0) > _SALE_STATE_RANK.get(found, 0):
            found = state
    return found


def sale_states_for_day(salon, day, client_ids):
    """The till-state map for one day and a set of clients.

    The same map :func:`blocks_for_day` builds for its blocks,
    exposed for callers describing several of the day's
    appointments at once (the day book's pack entries): build
    it once, read every appointment off it with
    :func:`sale_state_from`, and no appointment ever pays for
    its own pass over the sales table.
    """
    _, day_start, day_end = _day_bounds(salon, day)
    return _sale_states(salon, day_start, day_end, set(client_ids))


def sale_state_from(states, appt):
    """One appointment's till state from a day map built by
    :func:`sale_states_for_day` — the map twin of
    :func:`sale_state_for`."""
    return _state_for(states, appt)


def sale_state_for(salon, appt):
    """The till state of ONE appointment, from its own day's sales.

    The single-appointment twin of the map :func:`blocks_for_day`
    builds for a whole day — callers describing one block (the
    pack entry for a fresh booking) read the same law here.
    """
    states = sale_states_for_day(salon, appt.start, {appt.client_id})
    return _state_for(states, appt)


def day_appointments(members, day_start, day_end):
    """Read the requested day's rows before loading related records."""
    return Appointment.objects.filter(
        staff_member__in=members,
        start__lt=day_end,
        end__gt=day_start,
    ).exclude(status=Appointment.Status.CANCELLED)


def load_day_appointments(queryset):
    # Keep the date filter on the appointment collection so NEDB can use
    # its indexes. Load foreign keys only for the rows that matched.
    return list(queryset.order_by("start").prefetch_related(
        "client", "staff_member__staff_level", "service__category"
    ))


def blocks_for_day(salon, day, appointments=None, *, members=None, include_sale_states=True):
    """Per-staff columns of appointment blocks for ``salon`` on ``day``.

    Args:
        salon: ``saloncore.Salon`` instance.
        day: a ``datetime.date`` (a datetime is reduced to its date
            in the salon timezone, as in ``available_slots``).
        appointments: optionally, the day's already-fetched appointment rows.
        members: optionally, the already-fetched active salon staff.

    Returns:
        list of ``StaffDayColumn`` for every active staff member of
        the salon — including members with no blocks, so the UI can
        render an empty column — ordered by staff display name.
        Blocks are the day's non-cancelled appointments overlapping
        the day, ordered by start.
    """
    _, day_start, day_end = _day_bounds(salon, day)
    staff = (
        list(StaffMember.objects.filter(salon=salon, active=True))
        if members is None else members
    )
    if appointments is None:
        appointments = load_day_appointments(
            day_appointments(staff, day_start, day_end)
        )
    appointments = list(appointments)
    from bookings.patch_test import patch_test_flags_for
    patch_flags = patch_test_flags_for(appointments)
    sale_states = _sale_states(
        salon, day_start, day_end, {a.client_id for a in appointments}
    ) if include_sale_states else {}
    by_staff = {member.pk: [] for member in staff}
    for appt in appointments:
        patch_flag = patch_flags.get(appt.pk)
        by_staff[appt.staff_member_id].append(AppointmentBlock(
            appointment_id=appt.pk,
            staff_member_id=appt.staff_member_id,
            client_display_name=str(appt.client),
            service_name=appointment_service_label(appt),
            service_category_name=(
                appt.service.category.name if appt.service else ""
            ),
            start=appt.start,
            end=appt.end,
            status=appt.status,
            sale_state=_state_for(sale_states, appt),
            patch_test_flag=patch_flag is not None,
            patch_test_reason=patch_flag.reason if patch_flag else "",
            patch_test_label=patch_flag.label if patch_flag else "",
        ))
    return [
        StaffDayColumn(
            staff_member=member,
            online_bookable=member.online_bookable,
            blocks=tuple(by_staff[member.pk]),
        )
        for member in staff
    ]


def breaks_for_day(salon, day):
    """Placeholder: roster-derived non-available intervals for ``day``.

    There is no break / blocked-time model in the repo yet (see
    :mod:`bookings.availability`). Until one lands, a "break" here is
    any non-available interval *bounded by* free intervals for a
    staff member that day: the gaps between successive free intervals
    returned by ``available_slots``. Such a gap is either a booked
    appointment or a gap between roster windows (e.g. a lunch split
    in the roster) — both are time the day book must not offer.

    Reuses ``available_slots`` rather than re-deriving roster or
    appointment logic, so this stays correct when a real break model
    is subtracted there. Leading/trailing time outside the roster is
    unbounded and is not returned.

    Returns:
        list of ``StaffBreaks`` for staff with rostered time that
        weekday (the ``available_slots`` population), in staff
        display-name order; intervals may be empty.
    """
    results = []
    for availability in available_slots(salon, day):
        free = availability.intervals
        gaps = tuple(
            BreakInterval(start=free[i].end, end=free[i + 1].start)
            for i in range(len(free) - 1)
            if free[i + 1].start > free[i].end
        )
        results.append(StaffBreaks(
            staff_member=availability.staff_member, intervals=gaps,
        ))
    return results


def daybook_context(salon, day):
    """Plain-dict day book context combining blocks and breaks.

    Keys are documented in the module docstring. Columns follow
    ``blocks_for_day`` (all active staff); breaks are merged in by
    staff id, empty for staff with no rostered time that day.
    """
    day, _, _ = _day_bounds(salon, day)
    breaks = {entry.staff_member_id: entry.intervals
              for entry in breaks_for_day(salon, day)}
    columns = [{
        "staff_member": column.staff_member,
        "staff_member_id": column.staff_member_id,
        "display_name": column.display_name,
        "online_bookable": column.online_bookable,
        "blocks": list(column.blocks),
        "breaks": list(breaks.get(column.staff_member_id, ())),
    } for column in blocks_for_day(salon, day)]
    return {"salon": salon, "day": day, "columns": columns}
