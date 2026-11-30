"""The waitlist: capture, matching, and the desk's Book write.

A guest who can't get the slot they want joins the waitlist
with a name, a phone, a service, an optional preferred stylist,
and the date they're hoping for. The desk works the list from
the day book: when an appointment on that date is cancelled,
:func:`matching_entries` is who could take the freed slot, and
:func:`book_waitlist_entry` turns one entry into the real
appointment that fills it.

Validation mirrors the turn queue's join
(:mod:`onlinebooking.turn_join`): salon-scoped on every axis,
checked whole before the write, and any refusal raises
:class:`WaitlistError` and writes nothing. No client record is
created at join time — the client is found or created at Book
time, the way a converted turn does it
(:func:`bookings.turns.convert_to_appointment`).
"""

from datetime import timedelta

from django.db import transaction

from bookings.models import Appointment, WaitlistEntry
from clients.models import Client

__all__ = [
    "WaitlistError",
    "join_waitlist",
    "matching_entries",
    "book_waitlist_entry",
]

# Statuses the desk still works: an offered entry stays on the
# panel until it is booked, leaves, or its date passes.
ACTIVE_STATUSES = (WaitlistEntry.Status.WAITING, WaitlistEntry.Status.OFFERED)


class WaitlistError(ValueError):
    """A waitlist join or booking that must be refused."""


def _check_phone(phone):
    if len(phone) > WaitlistEntry._meta.get_field("phone").max_length:
        raise WaitlistError("That phone number is too long.")
    digits = "".join(ch for ch in phone if ch.isdigit())
    allowed = set("0123456789+()-. ")
    if any(ch not in allowed for ch in phone) or not 7 <= len(digits) <= 15:
        raise WaitlistError("Enter a valid phone number, or leave it blank.")


def join_waitlist(salon, *, guest_name, phone="", service=None,
                  preferred_staff=None, target_date=None):
    """Add a guest to ``salon``'s waitlist for ``target_date``.

    Returns the created ``WaitlistEntry`` (status ``waiting``).
    Raises :class:`WaitlistError` — writing nothing — when the
    salon is missing, the name is blank, the service is missing
    or not this salon's active menu, the preferred stylist is
    not this salon's, a given phone is not a plausible number,
    or no target date is given.
    """
    if salon is None:
        raise WaitlistError("This salon is not taking waitlist joins right now.")
    name = (guest_name or "").strip()
    if not name:
        raise WaitlistError("Add your name so we can call you.")
    if len(name) > WaitlistEntry._meta.get_field("guest_name").max_length:
        raise WaitlistError("That name is too long.")
    phone = (phone or "").strip()
    if phone:
        _check_phone(phone)
    if service is None or service.category.salon_id != salon.pk \
            or not service.active:
        raise WaitlistError("Pick a service from this salon's menu.")
    if preferred_staff is not None and preferred_staff.salon_id != salon.pk:
        raise WaitlistError("That stylist is not at this salon.")
    if target_date is None:
        raise WaitlistError("Pick the date you're hoping for.")
    return WaitlistEntry.objects.create(
        salon=salon,
        guest_name=name,
        phone=phone,
        service=service,
        preferred_staff=preferred_staff,
        target_date=target_date,
        status=WaitlistEntry.Status.WAITING,
    )


def matching_entries(salon, on_date, service=None):
    """Waiting waitlist entries for ``salon`` on ``on_date``.

    Arrival order, like the turn queue. When ``service`` is
    given, only entries hoping for that service match — the
    answer to "this cancelled slot is a haircut at 2pm, who
    wants it?".
    """
    if salon is None or on_date is None:
        return WaitlistEntry.objects.none()
    entries = WaitlistEntry.objects.filter(
        salon=salon,
        target_date=on_date,
        status=WaitlistEntry.Status.WAITING,
    )
    if service is not None:
        entries = entries.filter(service=service)
    return entries.order_by("created_at", "pk")


def _client_for_entry(entry):
    """The client a booked waitlist entry's appointment belongs to.

    The codebase's find-or-create, as the turn conversion does
    it: an existing client of the salon matched by the entry's
    phone wins; otherwise a client is created from the guest's
    name and phone.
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
def book_waitlist_entry(entry, *, staff_member, start):
    """Book ``entry`` into the day book with ``staff_member`` at ``start``.

    Creates the appointment shaped like the desk's own booking:
    one client (found by phone or created), the entry's service
    with its name snapshotted verbatim, the end the start plus
    the service's minutes, status booked, origin online (the
    guest joined through the online door). The entry flips to
    booked and links the appointment it became.

    Raises :class:`WaitlistError` — writing nothing — when the
    entry is no longer waiting or offered, has already been
    booked, has no service, the stylist is not this salon's, or
    ``start`` is not on the entry's target date.
    """
    if entry.appointment_id is not None or entry.status == \
            WaitlistEntry.Status.BOOKED:
        raise WaitlistError("This guest has already been booked.")
    if entry.status not in ACTIVE_STATUSES:
        raise WaitlistError("Only a waiting or offered entry can be booked.")
    if entry.service_id is None:
        raise WaitlistError("This entry has no service — it can't be booked.")
    if staff_member is None or staff_member.salon_id != entry.salon_id:
        raise WaitlistError("Pick a stylist at this salon.")
    if start is None or start.date() != entry.target_date:
        raise WaitlistError("The booking must land on the waitlist date.")
    minutes = entry.service.total_minutes or 60
    appointment = Appointment.objects.create(
        client=_client_for_entry(entry),
        staff_member=staff_member,
        service=entry.service,
        service_name=entry.service.name,
        start=start,
        end=start + timedelta(minutes=minutes),
        status=Appointment.Status.BOOKED,
        origin=Appointment.Origin.ONLINE,
    )
    entry.appointment = appointment
    entry.status = WaitlistEntry.Status.BOOKED
    entry.save(update_fields=["appointment", "status", "updated_at"])
    return appointment
