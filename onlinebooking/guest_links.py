"""Guest move/cancel via a signed link (SSR-2).

Service layer only — no views, no UI. A guest holding a signed
link (SSR-1: :mod:`bookings.signed_links`) can move or cancel
THE appointment the link was issued for, under the salon's own
rules. This module is the one place those rules are enforced
for the guest door:

* Token: verified through ``bookings.signed_links`` — unknown,
  expired, already-used, revoked, wrong-appointment, and
  wrong-scope tokens are all rejected there. A successful move
  or cancel CONSUMES the token (single use); a rejected attempt
  never does, so a guest who mistypes a time can retry.
* Cutoff: the salon's recorded cancellation/reschedule window
  is ``checkout.DepositPolicy.fee_within_hours`` (the window
  inside which the salon charges its cancellation fee; default
  24 hours for a salon that has not configured a policy — see
  ``DepositPolicy.for_salon``). A guest move/cancel is allowed
  only while the appointment's start is at least that many
  hours away. Inside the window the guest is referred to the
  desk (rejected here); the desk's own channels are unaffected.
* Deposit terms: the obligation already recorded on the
  booking (``deposit_due_amount`` / ``deposit_state``) is the
  booking's term — a move carries it over unchanged, and a
  cancel leaves the record intact for the desk to settle any
  fee against. No money moves here, ever (founding rule:
  provider-agnostic core, no provider code).
* Requested-stylist lock: a guest link can never change the
  stylist. There is deliberately no staff parameter: the move
  keeps ``appointment.staff_member`` — the stylist the guest
  booked (their requested stylist) — and availability is
  checked for that stylist only, even if another stylist is
  free at the requested time.
* Availability: a move must fit the shared sweep,
  ``bookings.availability.available_slots`` for the target day
  with the appointment's service — roster windows (patterns +
  overrides) minus blocking segments (PT-2 processing windows
  honoured) and breaks, with salon-wide resource saturation
  (RES-2) applied. The appointment's own current span is
  restored before the fit check, so moving within/overlapping
  its own old slot is not blocked by itself. Only
  booked/confirmed appointments can move or be cancelled (the
  lifecycle status rules).

No new salon-entered data is created: moves/cancels mutate the
existing appointment row only, so there is nothing new for
``salon_data`` to export (SSR-1's token rows are likewise
deliberately unexported — live credential hashes).
"""
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from bookings.availability import _merge, available_slots
from bookings.lifecycle import cancel_appointment
from bookings.models import Appointment
from bookings.signed_links import consume_token, verify_token
from checkout.models import DepositPolicy

__all__ = [
    "cancel_via_signed_link",
    "reschedule_via_signed_link",
    "validate_cancel_via_signed_link",
    "validate_reschedule_via_signed_link",
]

_RESCHEDULABLE = frozenset({
    Appointment.Status.BOOKED, Appointment.Status.CONFIRMED,
})


def _now(now):
    return now if now is not None else timezone.now()


def _check_cutoff(appointment, now):
    """Reject when ``appointment`` starts inside the salon window."""
    salon = appointment.staff_member.salon
    hours = DepositPolicy.for_salon(salon).fee_within_hours
    if appointment.start - now < timedelta(hours=hours):
        raise ValidationError(
            "This appointment is inside the salon's "
            f"{hours}-hour cancellation window — please contact "
            "the salon to change or cancel it."
        )


def _check_status(appointment, action):
    if appointment.status not in _RESCHEDULABLE:
        raise ValidationError(
            f"A {appointment.status} appointment cannot be {action}."
        )


def _fits_sweep(appointment, new_start, new_end):
    """True when the move fits ``available_slots`` for the locked stylist.

    The appointment's own current span is merged back into the
    candidate intervals (see module docstring) so it does not
    block its own move.
    """
    salon = appointment.staff_member.salon
    results = available_slots(
        salon, new_start, service=appointment.service)
    entry = next(
        (r for r in results
         if r.staff_member_id == appointment.staff_member_id), None)
    if entry is None:
        return False
    spans = [(i.start, i.end) for i in entry.intervals]
    spans.append((appointment.start, appointment.end))
    return any(
        s <= new_start and new_end <= e for s, e in _merge(spans))


def validate_reschedule_via_signed_link(raw_token, appointment,
                                        new_start, new_end=None, *,
                                        now=None):
    """Validate a guest move, writing nothing. Returns ``new_end``.

    Raises the same ``ValidationError`` the writer would raise.
    """
    now = _now(now)
    verify_token(raw_token, appointment, "reschedule")
    _check_status(appointment, "rescheduled")
    _check_cutoff(appointment, now)
    if timezone.is_naive(new_start):
        raise ValidationError({"new_start": "Must be a timezone-aware datetime."})
    if new_end is None:
        new_end = new_start + (appointment.end - appointment.start)
    if new_end <= new_start:
        raise ValidationError({"new_end": "End must be after start."})
    if new_start < now:
        raise ValidationError("Cannot move an appointment into the past.")
    if not _fits_sweep(appointment, new_start, new_end):
        raise ValidationError(
            "Requested time is outside rostered availability or "
            "unavailable for this stylist."
        )
    return new_end


def validate_cancel_via_signed_link(raw_token, appointment, *, now=None):
    """Validate a guest cancel, writing nothing. Returns ``cancelled``."""
    now = _now(now)
    verify_token(raw_token, appointment, "cancel")
    _check_status(appointment, "cancelled")
    _check_cutoff(appointment, now)
    return Appointment.Status.CANCELLED


@transaction.atomic
def reschedule_via_signed_link(raw_token, appointment, new_start,
                               new_end=None, *, now=None):
    """Move ``appointment`` to ``new_start`` via its signed link.

    Keeps the booked stylist and the recorded deposit terms,
    preserves the original duration when ``new_end`` is omitted,
    and consumes the token on success. Any rejection leaves the
    appointment and the token untouched.
    """
    new_end = validate_reschedule_via_signed_link(
        raw_token, appointment, new_start, new_end, now=now)
    appointment.start = new_start
    appointment.end = new_end
    appointment.save(update_fields=["start", "end", "updated_at"])
    consume_token(raw_token, appointment, "reschedule")
    return appointment


@transaction.atomic
def cancel_via_signed_link(raw_token, appointment, *, now=None):
    """Cancel ``appointment`` via its signed link, consuming the token.

    Delegates the status change to
    ``bookings.lifecycle.cancel_appointment`` (booked/confirmed
    only); the row and its recorded deposit terms are kept.
    """
    validate_cancel_via_signed_link(raw_token, appointment, now=now)
    appointment = cancel_appointment(appointment)
    consume_token(raw_token, appointment, "cancel")
    return appointment
