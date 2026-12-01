"""Appointment export service for a date range.

Backend only — no views, templates, or UI. Read-only: this service
never creates, edits, or deletes an appointment.

Founding rule (Exit Principle): anything a salon can enter, it can
fully export. This module exports one salon's appointments in a
date range as a plain, JSON-serializable list of dicts — one dict
per appointment, with exactly :data:`EXPORT_FIELDNAMES` keys:

- ``id``: the appointment's pk.
- ``client_id`` / ``staff_member_id``: the client / staff member pks.
- ``service_id``: the price-book service pk, or ``None`` when the
  appointment carries no service (see ``service_name``).
- ``service_name``: resolved exactly as the day book resolves it
  (:mod:`bookings.daybook`) — the live ``Service.name`` when a
  service is linked, otherwise the appointment's stored
  ``service_name`` snapshot, so snapshot-only appointments (service
  FK null, e.g. an imported service absent from the price book)
  still export with their name.
- ``start`` / ``end``: ISO-8601 strings, as stored.
- ``status``: the ``Appointment.status`` value.
- ``price``: see below.
- ``external_id``: the stored source id, verbatim (blank when the
  appointment was created directly in OpenSalon).
- ``origin``: the stored ``Appointment.origin`` value.
- ``price_override``: the desk's own price for this appointment,
  formatted like ``price`` (two decimal places, as a string), or
  ``None`` when the price book speaks. Distinct from the derived
  ``price`` below: this is a stored field, exported verbatim.
- ``deposit_due_amount`` / ``deposit_state``: the deposit
  obligation recorded on the booking (DEP-2), formatted like
  ``price`` / verbatim — the amount owed to hold the booking
  and its state, never money taken.
- ``corrective_of_id``: pk of the original appointment this
  visit corrects (SR-1), or ``None`` for ordinary appointments.
- ``recovery_promise``: what the guest was promised for the
  corrective visit, verbatim (blank when nothing was promised).
- ``payload``: the whole source record preserved verbatim on the
  appointment (DYOR section 9), as stored.
- ``service_name_snapshot``: the stored ``service_name`` snapshot,
  verbatim — unlike the resolved ``service_name`` above, this
  keeps the snapshot even when a linked service is later renamed.
- ``created_at`` / ``updated_at``: ISO-8601 strings, as stored.

Every concrete field of :class:`bookings.models.Appointment` is
represented above (``id``, the three FK ids, and each scalar);
``price`` is the only derived (non-model) key.

Price: ``Appointment`` stores no price (the import path documents
the same: the source price is not stored), so there is no charged
amount to export. ``price`` is therefore the *current* price-book
price for the appointment's service at the staff member's staff
level — the active ``ServicePrice`` for (service, staff level),
formatted to two decimal places as a string (``"85.00"``, as in
:mod:`catalog.export`, because ``Decimal`` is not
JSON-serializable). It is ``None`` when no such price exists: the
appointment has no service, the staff member has no staff level,
or no active price is entered for that pair. It is a price-book
lookup, never a historical amount charged, and never a float.

Scoping follows :mod:`bookings.search` and
:mod:`bookings.status_counts`: appointments belong to the salon via
both the client and the staff member (``client__salon`` and
``staff_member__salon``), never via the service, so snapshot-only
appointments are included.

Range: membership is by the appointment's ``start`` on a salon-local
date, in the salon's timezone (``bookings.availability._tz``, the
same handling the day book uses): the window is [start of
``date_from``, start of the day after ``date_to``) in that timezone.
Both bounds are inclusive local dates; datetimes are reduced to
their date in the salon timezone. An appointment spanning midnight
exports once, on the day it starts. A reversed range exports ``[]``.

Cancelled: cancelled appointments ARE included by default — an exit
export must be complete, and ``status`` is carried on every row so
callers can filter. Pass ``include_cancelled=False`` for the
day-book rule (cancelled appointments do not occupy the book).
Every other status is always included.

Staff filter: optional ``staff_member`` (default ``None``) restricts
the export to that one staff member's appointments, mirroring
:func:`bookings.breaks_export.export_breaks`. ``None`` is exactly
the previous salon-wide behaviour; a staff member from another
salon exports as ``[]`` because the salon scoping above never
matches their appointments. This filters a read only — it never
changes any appointment. :func:`export_appointments_csv` is the
CSV twin, built from the same rows so the two can never disagree.

Client filter: optional ``client`` (default ``None``) restricts
the export to that one client's appointments, composing with the
window, ``staff_member``, and ``include_cancelled`` filters.
``None`` is exactly the previous salon-wide behaviour; a client
from another salon exports as ``[]`` because the salon scoping
above never matches their appointments. This filters a read
only — it never changes any appointment's client.

Service filter: optional ``service`` (default ``None``) restricts
the export to appointments for that one price-book service,
composing with the window, ``staff_member``, ``client``, and
``include_cancelled`` filters. ``None`` is exactly the previous
salon-wide behaviour; a service from another salon exports as
``[]`` because no appointment in this salon's book carries it.
This filters a read only — it never changes any appointment's
service.

Ordering is deterministic: by ``start``, then ``id``.
"""
import csv
import io
import json
from datetime import datetime, time, timedelta
from decimal import Decimal

from bookings.availability import _tz
from bookings.models import Appointment
from saloncore.models import ServicePrice

__all__ = [
    "EXPORT_FIELDNAMES",
    "appointments_csv",
    "export_appointments",
    "export_appointments_csv",
]

#: Key order of every exported row.
EXPORT_FIELDNAMES = [
    "id",
    "client_id",
    "staff_member_id",
    "service_id",
    "service_name",
    "start",
    "end",
    "status",
    "price",
    "external_id",
    "origin",
    "price_override",
    "deposit_due_amount",
    "deposit_state",
    "corrective_of_id",
    "recovery_promise",
    "payload",
    "service_name_snapshot",
    "created_at",
    "updated_at",
]

_ZERO = Decimal("0.00")


def _money(value):
    return str(Decimal(value).quantize(_ZERO))


def _as_local_date(value, tz):
    if isinstance(value, datetime):
        return value.astimezone(tz).date() if value.tzinfo else value.date()
    return value


def export_appointments(salon, date_from, date_to=None, *,
                        include_cancelled=True, staff_member=None,
                        client=None, service=None):
    """Return ``salon``'s appointments in a date range as dict rows.

    Args:
        salon: ``saloncore.Salon`` instance to scope to. ``None``
            exports ``[]`` (an export is always one salon's book).
        date_from: first local date of the range, inclusive (a
            ``date``, or a datetime reduced to its date in the
            salon's timezone).
        date_to: last local date of the range, inclusive; defaults
            to ``date_from`` (a single-day export).
        include_cancelled: when True (default), cancelled
            appointments are included; when False they are excluded.
            See the module docstring for the rationale.
        staff_member: optional ``team.StaffMember`` instance (or
            its pk) restricting the export to that one staff
            member's appointments. Default ``None`` exports the
            whole salon, exactly as before.
        client: optional ``clients.Client`` instance (or its pk)
            restricting the export to that one client's
            appointments. Default ``None`` exports the whole
            salon, exactly as before.
        service: optional ``saloncore.Service`` instance (or its
            pk) restricting the export to appointments for that
            one service. Default ``None`` exports the whole
            salon, exactly as before.

    Returns:
        A list of dicts with exactly :data:`EXPORT_FIELDNAMES`
        keys, ordered by ``start``, then ``id``. An empty or
        reversed range exports as ``[]``.
    """
    if salon is None or date_from is None:
        return []
    tz = _tz(salon)
    first = _as_local_date(date_from, tz)
    last = _as_local_date(date_to, tz) if date_to is not None else first
    if last < first:
        return []
    window_start = datetime.combine(first, time.min, tzinfo=tz)
    window_end = datetime.combine(last + timedelta(days=1), time.min, tzinfo=tz)

    appointments = (
        Appointment.objects.filter(
            client__salon=salon, staff_member__salon=salon,
            start__gte=window_start, start__lt=window_end,
        )
        .select_related("service", "staff_member")
        .order_by("start", "id")
    )
    if not include_cancelled:
        appointments = appointments.exclude(status=Appointment.Status.CANCELLED)
    if staff_member is not None:
        appointments = appointments.filter(staff_member=staff_member)
    if client is not None:
        appointments = appointments.filter(client=client)
    if service is not None:
        appointments = appointments.filter(service=service)
    appointments = list(appointments)

    # One price-book query for every (service, staff level) pair in
    # the range, rather than a lookup per appointment.
    prices = {}
    pairs = {
        (appt.service_id, appt.staff_member.staff_level_id)
        for appt in appointments
        if appt.service_id is not None
        and appt.staff_member.staff_level_id is not None
    }
    if pairs:
        price_rows = ServicePrice.objects.filter(active=True).filter(
            service_id__in={service_id for service_id, _ in pairs},
            staff_level_id__in={level_id for _, level_id in pairs},
        )
        for row in price_rows:
            if (row.service_id, row.staff_level_id) in pairs:
                prices[(row.service_id, row.staff_level_id)] = row.amount

    rows = []
    for appt in appointments:
        amount = prices.get((appt.service_id, appt.staff_member.staff_level_id))
        rows.append({
            "id": appt.pk,
            "client_id": appt.client_id,
            "staff_member_id": appt.staff_member_id,
            "service_id": appt.service_id,
            "service_name": (
                appt.service.name if appt.service else appt.service_name
            ),
            "start": appt.start.isoformat() if appt.start else None,
            "end": appt.end.isoformat() if appt.end else None,
            "status": appt.status,
            "price": _money(amount) if amount is not None else None,
            "external_id": appt.external_id,
            "origin": appt.origin,
            "price_override": (
                _money(appt.price_override)
                if appt.price_override is not None else None
            ),
            "deposit_due_amount": _money(appt.deposit_due_amount),
            "deposit_state": appt.deposit_state,
            "corrective_of_id": appt.corrective_of_id,
            "recovery_promise": appt.recovery_promise,
            "payload": (
                dict(appt.payload) if isinstance(appt.payload, dict)
                else appt.payload
            ),
            "service_name_snapshot": appt.service_name,
            "created_at": (
                appt.created_at.isoformat() if appt.created_at else None
            ),
            "updated_at": (
                appt.updated_at.isoformat() if appt.updated_at else None
            ),
        })
    return rows


def _csv_cell(value):
    if isinstance(value, (dict, list, tuple, set)):
        return json.dumps(value, sort_keys=isinstance(value, dict))
    return value


def export_appointments_csv(salon, date_from, date_to=None, *,
                            include_cancelled=True, staff_member=None,
                            client=None, service=None):
    """Return ``salon``'s appointments in a date range as a CSV string.

    The CSV twin of :func:`export_appointments`: the header row is
    :data:`EXPORT_FIELDNAMES` and every data row comes from that
    service with the same arguments (including the optional
    ``staff_member``, ``client``, and ``service`` filters), so
    the two formats can never disagree. A nested dict/list value
    is JSON-encoded into its cell so nothing is dropped. An empty
    or reversed range exports as the header row alone. Lines end
    ``"\\n"``.
    """
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer, fieldnames=EXPORT_FIELDNAMES, lineterminator="\n")
    writer.writeheader()
    for row in export_appointments(
            salon, date_from, date_to,
            include_cancelled=include_cancelled,
            staff_member=staff_member, client=client, service=service):
        writer.writerow({key: _csv_cell(row.get(key))
                         for key in EXPORT_FIELDNAMES})
    return buffer.getvalue()


#: Alias, mirroring the naming convenience in sibling services.
appointments_csv = export_appointments_csv
