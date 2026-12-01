"""Forward generation and edit semantics for standing series (SA-1/SA-2).

Backend only — no views. ``occurrence_dates`` is the pure cadence
math; ``generate_appointments`` materialises Appointment rows up
to a horizon. Generation is idempotent: each generated row keys
back to (series, occurrence_date), that pair is unique on
Appointment, and existing occurrences are skipped — re-running
generation creates no duplicates, and a cancelled occurrence is
NOT resurrected (its row still holds the key).

Times are interpreted in the salon's timezone (the client's
salon, via ``bookings.availability._tz``); duration comes from
the service's ``total_minutes`` (60 minutes when the series has
no service). Inactive series generate nothing.
"""
import datetime

from bookings.availability import _tz
from bookings.models import Appointment

__all__ = ["occurrence_dates", "generate_appointments",
           "move_occurrence", "cancel_series",
           "propose_rebook_series", "create_rebook_series"]

DEFAULT_HORIZON_DAYS = 56
DEFAULT_DURATION_MINUTES = 60


def first_occurrence(series):
    """First date >= series.start_date falling on series.weekday."""
    delta = (series.weekday - series.start_date.weekday()) % 7
    return series.start_date + datetime.timedelta(days=delta)


def occurrence_dates(series, through=None):
    """All occurrence dates for ``series`` up to the bounds.

    Bounds, whichever cuts first: ``series.end_date``,
    ``series.occurrence_count``, and ``through`` (a date) when
    given. Unbounded series with no ``through`` yield only the
    first occurrence's cycle up to end/count — callers generating
    appointments always pass a horizon via generate_appointments.
    """
    dates = []
    skipped = set(series.skipped_dates or [])
    step = datetime.timedelta(weeks=max(series.interval_weeks or 1, 1))
    current = first_occurrence(series)
    seen = 0  # slots consumed, including skipped (moved-away) dates
    while True:
        if series.end_date is not None and current > series.end_date:
            break
        if through is not None and current > through:
            break
        if (series.occurrence_count is not None
                and seen >= series.occurrence_count):
            break
        seen += 1
        if current.isoformat() not in skipped:
            dates.append(current)
        current += step
        if through is None and series.end_date is None \
                and series.occurrence_count is None:
            break
    return dates


def generate_appointments(series, through=None, horizon_days=DEFAULT_HORIZON_DAYS):
    """Create Appointment rows for ``series``; return created rows.

    ``through`` (date) is the inclusive horizon; default is
    ``horizon_days`` from today in the salon timezone. Already-
    generated occurrences (any status) are skipped.
    """
    if not series.active:
        return []
    salon = series.client.salon
    tz = _tz(salon)
    if through is None:
        through = datetime.datetime.now(tz).date() + datetime.timedelta(
            days=horizon_days)
    minutes = DEFAULT_DURATION_MINUTES
    if series.service is not None:
        minutes = series.service.total_minutes or DEFAULT_DURATION_MINUTES
    existing = set(
        Appointment.objects.filter(
            standing_series=series).values_list("occurrence_date", flat=True))
    created = []
    for day in occurrence_dates(series, through=through):
        if day in existing:
            continue
        start = datetime.datetime.combine(day, series.start_time, tzinfo=tz)
        appt = Appointment(
            client=series.client, staff_member=series.staff_member,
            service=series.service,
            service_name=series.service.name if series.service else "",
            start=start, end=start + datetime.timedelta(minutes=minutes),
            standing_series=series, occurrence_date=day)
        appt.save()
        created.append(appt)
    return created


# --- SA-2: series edit semantics -------------------------------------------


def _terminal_statuses():
    from bookings.models import Appointment as _A
    return {_A.Status.COMPLETED, _A.Status.CANCELLED, _A.Status.NO_SHOW}


def move_occurrence(appointment, new_start):
    """Move ONE occurrence of a series to ``new_start`` (datetime).

    The appointment is detached from its series (standing_series
    and occurrence_date cleared) and shifted, preserving duration.
    Its original occurrence date is recorded in the series'
    ``skipped_dates`` so forward generation never resurrects that
    slot. Every other occurrence is untouched. Returns the moved
    appointment. Raises ValueError if the appointment is not a
    series occurrence or is already in a terminal state.
    """
    from bookings.models import Appointment as _A
    if appointment.standing_series_id is None:
        raise ValueError("appointment is not an occurrence of a series")
    if appointment.status in _terminal_statuses():
        raise ValueError("cannot move a completed, cancelled or no-show occurrence")
    series = appointment.standing_series
    original_date = appointment.occurrence_date or appointment.start.date()
    skipped = set(series.skipped_dates or [])
    skipped.add(original_date.isoformat())
    series.skipped_dates = sorted(skipped)
    series.save(update_fields=["skipped_dates", "updated_at"])
    duration = appointment.end - appointment.start
    appointment.standing_series = None
    appointment.occurrence_date = None
    appointment.start = new_start
    appointment.end = new_start + duration
    appointment.save()
    return appointment


def cancel_series(series, effective_date=None):
    """Cancel a whole series from ``effective_date`` (default: today
    in the salon timezone).

    Occurrences on/after the effective date that are not already
    terminal are cancelled; earlier and terminal occurrences are
    untouched. The series is deactivated and stamped
    ``cancelled_on`` so no further generation occurs. Returns the
    list of appointments cancelled by this call (idempotent: a
    second call cancels nothing new).
    """
    from bookings.models import Appointment as _A
    if effective_date is None:
        tz = _tz(series.client.salon)
        effective_date = datetime.datetime.now(tz).date()
    terminal = _terminal_statuses()
    future = _A.objects.filter(
        standing_series=series, occurrence_date__gte=effective_date)
    cancelled = []
    for appt in future:
        if appt.status in terminal:
            continue
        appt.status = _A.Status.CANCELLED
        appt.save(update_fields=["status", "updated_at"])
        cancelled.append(appt)
    series.active = False
    series.cancelled_on = effective_date
    series.save(update_fields=["active", "cancelled_on", "updated_at"])
    return cancelled


def propose_rebook_series(appointment, cadence="weekly", interval_weeks=None,
                          occurrence_count=None, end_date=None):
    """Propose (unsaved) a StandingSeries repeating a COMPLETED
    appointment — the checkout rebook prompt's backend.

    Weekday/time come from the appointment's local start; the
    series' start_date is the next occurrence one interval after
    the completed visit. Raises ValueError for a non-completed
    appointment. Web UI hook for the prompt itself is a follow-up.
    """
    from bookings.models import Appointment as _A, StandingSeries
    if appointment.status != _A.Status.COMPLETED:
        raise ValueError("a rebook series can only be proposed from a completed appointment")
    tz = _tz(appointment.client.salon)
    local_start = appointment.start.astimezone(tz)
    interval = interval_weeks or (
        2 if cadence == StandingSeries.Cadence.FORTNIGHTLY else 1)
    return StandingSeries(
        client=appointment.client, staff_member=appointment.staff_member,
        service=appointment.service, cadence=cadence,
        interval_weeks=interval, weekday=local_start.weekday(),
        start_time=local_start.time().replace(tzinfo=None),
        start_date=local_start.date() + datetime.timedelta(weeks=interval),
        end_date=end_date, occurrence_count=occurrence_count, active=True)


def create_rebook_series(appointment, generate=True, **kwargs):
    """Create (and by default forward-generate) the rebook series
    proposed from a completed appointment. Returns the series."""
    series = propose_rebook_series(appointment, **kwargs)
    series.save()
    if generate:
        generate_appointments(series)
    return series
