"""FREE TURN queue reads.

The walk-in turn queue is arrival order: the waiting entries for
a salon, oldest first. A turn counts as taken by the staff member
assigned to it once the guest is in service or done; turns are a
same-day affair, so "today" is the entry's arrival date.
"""

from django.db.models import Count, Max

from bookings.models import TurnEntry

TAKEN_STATUSES = (TurnEntry.Status.IN_SERVICE, TurnEntry.Status.DONE)


def waiting_queue(salon):
    """Waiting turn entries for ``salon``, in arrival order."""
    if salon is None:
        return TurnEntry.objects.none()
    return TurnEntry.objects.filter(
        salon=salon, status=TurnEntry.Status.WAITING
    ).order_by("created_at", "pk")


def turns_taken_today(salon, staff_member, date):
    """How many turns ``staff_member`` took at ``salon`` on ``date``.

    Counts only entries that reached in service or done, credited
    to the member they were assigned to.
    """
    if salon is None or staff_member is None:
        return 0
    return TurnEntry.objects.filter(
        salon=salon,
        assigned_staff=staff_member,
        status__in=TAKEN_STATUSES,
        created_at__date=date,
    ).count()


def taken_map(salon, date):
    """{staff_member_id: (turns taken, last taken at)} for one day.

    One grouped pass over the day's taken entries, however many
    members the floor has. The board's counters and the rotation
    both read their fairness facts here: on a scan-priced store
    the per-member reads this replaces (a count and a latest-row
    lookup for every eligible member) cost a full pass each, so
    the board's price grew with the size of the team. Counts and
    last-taken stamps are exactly :func:`turns_taken_today`'s and
    the rotation's latest-entry read, grouped by assignee.
    """
    if salon is None:
        return {}
    rows = (
        TurnEntry.objects.filter(
            salon=salon,
            status__in=TAKEN_STATUSES,
            created_at__date=date,
            assigned_staff__isnull=False,
        )
        .values("assigned_staff_id")
        .annotate(n=Count("id"), last=Max("created_at"))
    )
    return {
        row["assigned_staff_id"]: (row["n"], row["last"]) for row in rows
    }


# --- Rotation: who is up next -------------------------------------------
#
# Eligibility is read from the same two sources of truth the rest of
# the product reads: the roster resolver (team.availability — who is
# working that day, overrides first) and the capability rule
# (team.capabilities — who performs a service). The per-staff online
# booking toggle is NOT applied here: it governs the online door,
# and the turn queue is the in-salon floor.

from datetime import datetime, timezone as _dt_timezone

from django.utils import timezone

from team.availability import salon_roster
from team.capabilities import performer_ids

_NEVER = datetime.min.replace(tzinfo=_dt_timezone.utc)


def eligible_staff(salon, on_date, service=None, *, rostered=None):
    """Members working ``on_date`` at ``salon``, capability-filtered.

    When ``service`` is given, only members who perform it (per the
    capability rule) are eligible; an open service restricts nobody.
    Ordered by display name (StaffMember's default ordering).
    """
    if salon is None or on_date is None:
        return []
    members = rostered
    if members is None:
        members = [
            avail.staff_member for avail in salon_roster(salon, on_date)
            if avail.is_working
        ]
    if service is not None:
        ids = performer_ids(salon, service)
        if ids is not None:
            members = [m for m in members if m.pk in ids]
    return members


def _last_taken_at(salon, staff_member, on_date):
    """When ``staff_member`` last took a turn at ``salon`` that day."""
    rows = TurnEntry.objects.filter(
        salon=salon,
        assigned_staff=staff_member,
        status__in=TAKEN_STATUSES,
        created_at__date=on_date,
    ).order_by("-created_at", "-pk")
    entry = rows.first()
    return entry.created_at if entry else None


def next_up(salon, on_date, service=None, taken=None, *, rostered=None):
    """The member whose turn it is, or None when nobody is eligible.

    Fairness order: fewest turns taken today first; among equals,
    the member whose last turn was longest ago (never today = first);
    member id breaks any remaining tie, so the answer is stable.

    ``taken`` is a :func:`taken_map` the caller already built for
    the day; without one the map is built here — either way the
    fairness facts cost one grouped pass, never a scan per member.
    """
    members = eligible_staff(salon, on_date, service=service, rostered=rostered)
    if not members:
        return None
    if taken is None:
        taken = taken_map(salon, on_date)

    def key(member):
        count, last = taken.get(member.pk, (0, None))
        return (
            count,
            last if last is not None else _NEVER,
            member.pk,
        )

    return min(members, key=key)


def call_next(salon, on_date):
    """Call the first callable entry in the queue, or None.

    Rotation is a salon setting (Salon.turn_rotation_enabled) and
    is OFF by default: with it off this returns None and changes
    nothing — the desk works the queue by hand with the board's
    per-entry actions.

    With rotation on, entries are considered in arrival order and
    the first callable one is called:

    - An entry with a requested_staff is LOCKED to that stylist:
      callable only when the requested stylist is eligible today
      (roster + capability for the entry's service), and then
      assigned to the requested stylist — never the rotation pick.
      A locked entry whose stylist is not eligible today is
      skipped for this call (call-around) and stays waiting.
    - An entry with no request is assigned by the rotation
      (next_up, whose capability filter reads the entry's own
      service); if nobody eligible can take it, it is skipped too.

    Returns the called entry, or None when no entry is callable.
    """
    if salon is None or not salon.turn_rotation_enabled:
        return None
    for entry in waiting_queue(salon).select_related("requested_staff"):
        if entry.requested_staff_id:
            eligible = eligible_staff(salon, on_date, service=entry.service)
            if not any(m.pk == entry.requested_staff_id for m in eligible):
                continue
            member = entry.requested_staff
        else:
            member = next_up(salon, on_date, service=entry.service)
            if member is None:
                continue
        entry.assigned_staff = member
        entry.status = TurnEntry.Status.CALLED
        entry.called_at = timezone.now()
        entry.save(update_fields=["assigned_staff", "status", "called_at", "updated_at"])
        return entry
    return None


# --- Conversion: a turn becomes a day-book appointment -------------------
#
# One tap on the board turns a waiting/called queue entry into a
# real appointment starting now, shaped exactly like the desk's
# own booking (webui's _do_create): one client, one stylist, one
# service, the service's name snapshotted verbatim, the end the
# start plus the service's minutes, and no availability veto —
# the guest is standing in the salon and the desk is seating
# them, so the book records it and renders any overlap. The
# appointment's origin is "walk_in": the channel that knows it
# came from a turn says so.

from datetime import timedelta

from django.db import transaction

from bookings.models import Appointment
from clients.models import Client

CONVERTIBLE_STATUSES = (TurnEntry.Status.WAITING, TurnEntry.Status.CALLED)


def _client_for_turn(entry):
    """The client a converted turn's appointment belongs to.

    The codebase's find-or-create, as the online door does it:
    an existing client of the salon matched by the entry's
    phone wins; otherwise a client is created from the guest's
    name and phone, the way the desk creates one for a new
    walk-in. The appointment's client FK is required, so a
    conversion always lands on one of these two.
    """
    if entry.phone:
        client = Client.objects.filter(
            salon=entry.salon, phone=entry.phone
        ).first()
        if client is not None:
            return client
    parts = entry.guest_name.strip().split(None, 1)
    first = parts[0] if parts else ""
    last = parts[1] if len(parts) > 1 else ""
    return Client.objects.create(
        salon=entry.salon, first_name=first, last_name=last,
        phone=entry.phone,
    )


@transaction.atomic
def convert_to_appointment(entry, *, now=None):
    """Book ``entry`` into the day book as an appointment at ``now``.

    Creates today's appointment for the entry's service with the
    entry's stylist — ``assigned_staff`` when the turn has been
    assigned, else the guest's ``requested_staff`` — starting at
    ``now`` (defaults to the current time), lasting the service's
    total minutes, status booked, origin walk-in. The entry
    flips to in service, is credited to that stylist, is seated
    at ``now``, and links the appointment it became.

    Raises ``ValueError`` — writing nothing — when the entry has
    already been converted, is no longer waiting or called, has
    no service, or has no stylist yet (the desk seats/assigns
    first, then books).
    """
    if entry.appointment_id is not None:
        raise ValueError("This turn has already been booked.")
    if entry.status not in CONVERTIBLE_STATUSES:
        raise ValueError(
            "Only a waiting or called turn can be booked."
        )
    if entry.service_id is None:
        raise ValueError(
            "This turn has no service yet — add one before booking."
        )
    stylist = entry.assigned_staff or entry.requested_staff
    if stylist is None:
        raise ValueError(
            "This turn has no stylist yet — seat or assign it before booking."
        )
    start = now if now is not None else timezone.now()
    minutes = entry.service.total_minutes or 60
    appointment = Appointment.objects.create(
        client=_client_for_turn(entry),
        staff_member=stylist,
        service=entry.service,
        service_name=entry.service.name,
        start=start,
        end=start + timedelta(minutes=minutes),
        status=Appointment.Status.BOOKED,
        origin=Appointment.Origin.WALK_IN,
    )
    entry.appointment = appointment
    entry.assigned_staff = stylist
    entry.status = TurnEntry.Status.IN_SERVICE
    if entry.seated_at is None:
        entry.seated_at = start
    entry.save(update_fields=[
        "appointment", "assigned_staff", "status", "seated_at", "updated_at",
    ])
    return appointment
