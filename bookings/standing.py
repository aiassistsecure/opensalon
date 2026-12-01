"""Forward generation for standing appointment series (SA-1).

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

__all__ = ["occurrence_dates", "generate_appointments"]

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
    step = datetime.timedelta(weeks=max(series.interval_weeks or 1, 1))
    current = first_occurrence(series)
    while True:
        if series.end_date is not None and current > series.end_date:
            break
        if through is not None and current > through:
            break
        if (series.occurrence_count is not None
                and len(dates) >= series.occurrence_count):
            break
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
