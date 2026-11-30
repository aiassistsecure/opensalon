"""Online booking service: the public-booking write/read path.

Backend only — no views, templates, or salon branding (branding is
a UI-track concern). This module is a thin gate over the existing
services; it duplicates no availability or lifecycle logic:

* :func:`bookable_slots` delegates to
  ``bookings.availability.available_slots(..., online_only=True)``,
  so only rostered time (minus existing appointments, long enough
  for the service) is offered, and only for active staff whose
  per-staff online-booking toggle (``StaffMember.online_bookable``)
  is ON. Toggle-off staff never appear; unrostered time is never
  offered.
* :func:`create_online_booking` delegates to
  ``bookings.lifecycle.create_appointment(..., online=True)``,
  which re-checks the toggle and rostered availability at write
  time. The toggle is also checked here first so a direct call
  fails with a clear online-booking message even before the
  lifecycle checks run.
* :func:`reschedule_online_booking` delegates to
  ``bookings.lifecycle.reschedule_appointment``, which enforces
  reschedulable status and rostered availability (excluding the
  appointment itself) at write time. The toggle is checked here
  first — lifecycle reschedule has no online flag — so a staff
  member whose toggle has been turned off since booking cannot
  be moved through online booking. When a staff change is
  requested, the NEW member's toggle is the one checked (the
  same rule :func:`create_online_booking` applies at creation);
  the current member's toggle check stays for the no-change
  path. Salon, active, capability, and availability validation
  for the new member is owned by the lifecycle delegate, via
  its existing ``new_staff_member`` parameter.
* :func:`cancel_online_booking` delegates to
  ``bookings.lifecycle.cancel_appointment``, which enforces
  cancellable status (booked/confirmed only) via the lifecycle
  transition table. Cancelling is idempotent here: an already-
  cancelled appointment is returned unchanged instead of raising,
  while any other non-cancellable status (e.g. completed, from
  any channel) is rejected by the lifecycle delegate. No toggle
  check: a client must be able to cancel even if the staff
  member's online-booking toggle has since been turned off.
* Deposits: a created booking records the obligation the
  salon's ``checkout.DepositPolicy`` puts on it —
  :func:`deposit_dues` is the one arithmetic (the policy's own
  ``deposit_due`` over the booking's price-book total), and
  ``create_online_booking`` stamps the amount + ``due`` state
  on the appointment. The obligation only: no money moves
  here, and money actually taken is ``checkout.Deposit``'s
  record, never the appointment's.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError

from bookings.availability import available_slots
from bookings.lifecycle import (
    cancel_appointment,
    create_appointment,
    reschedule_appointment,
    validate_create_appointment,
    validate_reschedule_appointment,
    validate_transition_status,
)
from bookings.models import Appointment
from checkout.models import DepositPolicy
from saloncore.models import ServicePrice, StaffLevel

_ZERO = Decimal("0.00")


def bookable_slots(salon, service, day):
    """Bookable free intervals for ``salon`` on ``day`` for ``service``.

    Args:
        salon: ``saloncore.Salon`` instance.
        service: ``saloncore.Service`` to book; only intervals at
            least ``service.total_minutes`` long are returned.
        day: a ``datetime.date`` (a datetime is reduced to its date
            in the salon timezone, per ``available_slots``).

    Returns:
        list of ``bookings.availability.StaffAvailability`` for
        online-bookable staff only, as returned by
        ``available_slots(..., online_only=True)``.
    """
    return available_slots(salon, day, service=service, online_only=True)


def deposit_dues(salon, services, staff_members):
    """Deposit owed per (service, staff member) pair, for display
    and recording: ``{(service_id, staff_member_id): Decimal}``.

    The math is the salon's ``DepositPolicy.deposit_due`` — never
    re-implemented — over the booking's total: the price book's
    active row at the stylist's own level, falling back to the
    Base (menu) row, the same resolution the day book reads. A
    service with no price row has no total, so no deposit is
    ever invented for it. Pairs owing nothing are omitted. The
    policy is the salon's effective one
    (``DepositPolicy.for_salon``): a salon that has never
    configured a policy runs on the default — percent mode at
    25% — and only an explicit ``none`` policy opts out.
    """
    policy = DepositPolicy.for_salon(salon)
    if policy.kind == DepositPolicy.Kind.NONE:
        return {}
    services = list(services)
    staff_members = list(staff_members)
    if not services or not staff_members:
        return {}
    base = StaffLevel.objects.filter(salon=salon, name="Base").first()
    base_id = base.pk if base is not None else None
    level_ids = {m.staff_level_id for m in staff_members} - {None}
    if base_id is not None:
        level_ids.add(base_id)
    prices = {
        (row.service_id, row.staff_level_id): row.amount
        for row in ServicePrice.objects.filter(
            active=True, service__in=services,
            staff_level_id__in=level_ids,
        )
    }
    dues = {}
    for service in services:
        for member in staff_members:
            total = prices.get((service.pk, member.staff_level_id))
            if total is None and base_id is not None:
                total = prices.get((service.pk, base_id))
            if total is None:
                continue
            due = policy.deposit_due(total)
            if due > 0:
                dues[(service.pk, member.pk)] = due
    return dues


def deposit_due_for(salon, service, staff_member):
    """The deposit one online booking owes (``Decimal``).

    Zero when the salon takes no deposit on it — an explicit
    ``none`` policy, a policy whose math lands on zero, or a
    service with no price row to take a deposit against. A
    salon with no policy at all owes the default (25%).
    """
    return deposit_dues(salon, [service], [staff_member]).get(
        (service.pk, staff_member.pk), _ZERO
    )


def create_online_booking(*, client, staff_member, service, start,
                          end=None, note="", note_author=""):
    """Create an appointment through online booking.

    Rejects staff whose online-booking toggle is OFF with
    ``ValidationError`` (creating nothing); otherwise delegates to
    ``bookings.lifecycle.create_appointment`` with ``online=True``,
    so rostered-availability, cross-salon, active, and overlap
    rules are enforced by that one service. ``end`` defaults there
    to ``start`` plus the service's total minutes, and a non-empty
    ``note`` becomes an appointment-only note. The created
    appointment is marked ``origin="online"`` and, when the
    salon's deposit policy puts a deposit on the booking, records
    the obligation (``deposit_due_amount`` + ``deposit_state``)
    — the amount owed to hold the booking, never money taken.
    """
    if not staff_member.online_bookable:
        raise ValidationError(
            "This staff member is not bookable online."
        )
    appointment = create_appointment(
        client=client, staff_member=staff_member, service=service,
        start=start, end=end, note=note, note_author=note_author,
        online=True,
    )
    appointment.origin = Appointment.Origin.ONLINE
    appointment.save(update_fields=["origin", "updated_at"])
    due = deposit_due_for(staff_member.salon, service, staff_member)
    if due > 0:
        appointment.deposit_due_amount = due
        appointment.deposit_state = Appointment.DepositState.DUE
        appointment.save(
            update_fields=[
                "deposit_due_amount", "deposit_state", "updated_at",
            ]
        )
    return appointment


def validate_create_online_booking(*, client, staff_member, service, start,
                                   end=None):
    """Validate a ``create_online_booking`` call, writing nothing.

    Returns the resolved ``end``. Raises the same
    ``ValidationError`` the writer would raise. Safe for
    ``--dry-run`` previews on every backend (including NEDB,
    where a rolled-back transaction does not undo writes).
    """
    if not staff_member.online_bookable:
        raise ValidationError(
            "This staff member is not bookable online."
        )
    return validate_create_appointment(
        client=client, staff_member=staff_member, service=service,
        start=start, end=end, online=True)


def _check_reschedule_toggle(appointment, new_staff_member):
    """Toggle gate for an online reschedule.

    With a staff change, the NEW member must be online-bookable
    (the creation rule); without one, the current member's
    toggle check applies, unchanged.
    """
    target = new_staff_member or appointment.staff_member
    if not target.online_bookable:
        raise ValidationError(
            "This staff member is not bookable online."
        )


def validate_reschedule_online_booking(appointment, new_start, new_end=None,
                                       *, new_staff_member=None):
    """Validate a ``reschedule_online_booking`` call, writing nothing.

    Returns the resolved ``new_end``. Raises the same
    ``ValidationError`` the writer would raise. Safe for
    ``--dry-run`` previews on every backend (including NEDB).
    """
    _check_reschedule_toggle(appointment, new_staff_member)
    resolved_end, _staff = validate_reschedule_appointment(
        appointment, new_start, new_end, new_staff_member=new_staff_member)
    return resolved_end


def validate_cancel_online_booking(appointment):
    """Validate a ``cancel_online_booking`` call, writing nothing.

    Returns the status the writer would leave: ``cancelled`` —
    including for an already-cancelled appointment, which the
    writer returns unchanged (idempotent). Raises the same
    ``ValidationError`` the writer would raise otherwise. Safe
    for ``--dry-run`` previews on every backend (including NEDB).
    """
    if appointment.status != Appointment.Status.CANCELLED:
        validate_transition_status(appointment, Appointment.Status.CANCELLED)
    return Appointment.Status.CANCELLED


def reschedule_online_booking(appointment, new_start, new_end=None,
                              *, new_staff_member=None):
    """Move an existing online-booked appointment to a new start time.

    Rejects the move with ``ValidationError`` (leaving the
    appointment unchanged) when the relevant staff member's
    online-booking toggle is OFF — the NEW member's when
    ``new_staff_member`` is given, otherwise the appointment's
    current member's; otherwise delegates to
    ``bookings.lifecycle.reschedule_appointment`` (passing
    ``new_staff_member`` through to its existing parameter, so
    salon, active, capability, reschedulable-status, and
    rostered-availability rules — the new slot must fit rostered,
    unoccupied time for the target member, excluding this
    appointment itself — are enforced by that one service).
    ``new_end`` defaults there to ``new_start`` plus the
    appointment's original duration.
    """
    _check_reschedule_toggle(appointment, new_staff_member)
    return reschedule_appointment(
        appointment, new_start, new_end, new_staff_member=new_staff_member)


def cancel_online_booking(appointment):
    """Cancel an appointment through online booking, idempotently.

    If ``appointment`` is already cancelled, return it unchanged
    (no error, no second transition) so a repeated cancel — a
    double tap, a retried request — yields the same result.
    Otherwise delegate to
    ``bookings.lifecycle.cancel_appointment``, so only
    booked/confirmed appointments can be cancelled and every
    other status (arrived, in service, completed, no-show) raises
    ``ValidationError`` — including a completed appointment
    however it was booked. The row is kept; the slot is freed
    because availability already excludes cancelled appointments.
    """
    if appointment.status == Appointment.Status.CANCELLED:
        return appointment
    return cancel_appointment(appointment)
