"""FREE TURN guest self-join through the door QR code (write path).

Backend only — the public page lives in webui, like the rest of
online booking; this module is the validated write it lands on.

A walk-in scans the QR code at the door and joins the turn queue
themselves: name, an optional phone, a service, and optionally a
stylist they'd like to ask for. The join creates exactly one
``bookings.TurnEntry`` with ``source="qr"`` and
``status="waiting"`` — the same queue the desk board reads
(:mod:`bookings.turns`), in the same arrival order. Nothing else
is stored: no client record is created or matched, and no
position number is ever written — a guest's place is counted
from the waiting queue at read time (:func:`queue_position`).

Salon-scoped on every axis, validated whole before the write:

* the guest name is required (stripped, within the model's
  length);
* the service is required and must be an active service of this
  salon (a service reaches its salon through its category);
* a requested stylist, when given, must be a staff member of
  this salon — it is recorded as the guest's preference only;
  the rotation, not the request, decides who is called
  (see :func:`bookings.turns.call_next`);
* the phone is optional, but when given it must look like a
  phone number (7–15 digits, ordinary punctuation allowed) and
  fit the model's field.

Any refusal raises :class:`TurnJoinError` and writes nothing.
"""

from bookings.models import TurnEntry
from bookings.turns import waiting_queue

__all__ = ["TurnJoinError", "join_turn_queue", "queue_position"]


class TurnJoinError(ValueError):
    """A guest join that must be refused, with a guest-safe reason."""


def _check_phone(phone):
    if len(phone) > TurnEntry._meta.get_field("phone").max_length:
        raise TurnJoinError("That phone number is too long.")
    digits = "".join(ch for ch in phone if ch.isdigit())
    allowed = set("0123456789+()-. ")
    if any(ch not in allowed for ch in phone) or not 7 <= len(digits) <= 15:
        raise TurnJoinError("Enter a valid phone number, or leave it blank.")


def join_turn_queue(salon, *, guest_name, phone="", service=None,
                    requested_staff=None):
    """Add a guest to ``salon``'s turn queue from the QR door page.

    Returns the created ``TurnEntry`` (source ``qr``, status
    ``waiting``). Raises :class:`TurnJoinError` — writing
    nothing — when the salon is missing, the name is blank, the
    service is missing or not this salon's, the requested
    stylist is not this salon's, or a given phone is not a
    plausible number.
    """
    if salon is None:
        raise TurnJoinError("This salon is not taking walk-ins right now.")
    name = (guest_name or "").strip()
    if not name:
        raise TurnJoinError("Add your name so we can call you.")
    if len(name) > TurnEntry._meta.get_field("guest_name").max_length:
        raise TurnJoinError("That name is too long.")
    phone = (phone or "").strip()
    if phone:
        _check_phone(phone)
    if service is None or service.category.salon_id != salon.pk \
            or not service.active:
        raise TurnJoinError("Pick a service from this salon's menu.")
    if requested_staff is not None and requested_staff.salon_id != salon.pk:
        raise TurnJoinError("That stylist is not at this salon.")
    return TurnEntry.objects.create(
        salon=salon,
        guest_name=name,
        phone=phone,
        service=service,
        requested_staff=requested_staff,
        status=TurnEntry.Status.WAITING,
        source=TurnEntry.Source.QR,
    )


def queue_position(salon, entry):
    """``entry``'s 1-based place in ``salon``'s waiting queue.

    Counted from arrival order via :func:`bookings.turns.waiting_queue`
    — the number of waiting entries ahead of this one, plus one.
    Returns ``None`` when the entry is not currently waiting
    (already called, or another salon's).
    """
    if salon is None or entry is None or entry.salon_id != salon.pk:
        return None
    ahead = waiting_queue(salon).filter(
        created_at__lt=entry.created_at,
    ).count() + waiting_queue(salon).filter(
        created_at=entry.created_at, pk__lt=entry.pk,
    ).count()
    if entry.status != TurnEntry.Status.WAITING:
        return None
    return ahead + 1
