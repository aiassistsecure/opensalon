"""Gap-aware ranking of candidate booking slots (GB-2).

Pure service module — no views, no UI, nothing stored. ONE shared
implementation for both doors: online booking
(:func:`onlinebooking.slots.available_slots`) returns its start
times in this order, and the desk door (:func:`desk_slot_starts`,
built on :func:`bookings.availability.available_slots`) returns
the same order for the same staff/day/service.

Scoring (per candidate slot, against the day's gaps from
:func:`bookings.gaps.find_gaps` with the same threshold):

* Find the gap containing the slot's whole span. A slot in no
  reported gap ranks last (category 3).
* ``left`` = minutes from the gap start to the slot start;
  ``right`` = minutes from the slot end to the gap end. A
  remainder of 0 is clean (the slot touches that edge), a
  remainder >= ``threshold_minutes`` is still usable time, and
  0 < remainder < threshold is an *unusable fragment*.
* Sort key, ascending: ``(category, fragment_count,
  total_remainder, start)`` where category is 0 for an exact
  fill (both remainders 0), 1 for a clean fill (no unusable
  fragment), 2 for a fragmenting fill (one or two unusable
  remainders), 3 for a slot in no gap. ``fragment_count`` is the
  number of unusable remainders (0, 1 or 2); ``total_remainder``
  is ``left + right`` so, within a category, the slot that
  consumes the most of its gap wins. Ties break deterministically
  by start time, so equal scores keep chronological order.
"""
from datetime import timedelta

from bookings.availability import available_slots as _availability
from bookings.gaps import DEFAULT_THRESHOLD_MINUTES, find_gaps

__all__ = [
    "score_slot", "rank_slot_starts", "rank_slots", "desk_slot_starts",
]

_STEP = timedelta(minutes=15)


def _duration_minutes(service_duration):
    if isinstance(service_duration, timedelta):
        minutes = service_duration // timedelta(minutes=1)
    elif hasattr(service_duration, "total_minutes"):
        minutes = int(service_duration.total_minutes)
    elif isinstance(service_duration, (int, float)):
        minutes = int(service_duration)
    else:
        raise TypeError("service_duration must be minutes, a timedelta, "
                        "or an object with total_minutes")
    if minutes <= 0:
        raise ValueError("service_duration must be positive")
    return minutes


def score_slot(start, duration_minutes, gaps, *,
               threshold_minutes=DEFAULT_THRESHOLD_MINUTES):
    """Sort key for one candidate ``start`` (see module docstring)."""
    if threshold_minutes is None:
        threshold_minutes = DEFAULT_THRESHOLD_MINUTES
    end = start + timedelta(minutes=duration_minutes)
    for gap in gaps:
        if gap.start <= start and end <= gap.end:
            left = (start - gap.start) // timedelta(minutes=1)
            right = (gap.end - end) // timedelta(minutes=1)
            fragments = sum(
                1 for r in (left, right) if 0 < r < threshold_minutes)
            if left == 0 and right == 0:
                category = 0
            elif fragments == 0:
                category = 1
            else:
                category = 2
            return (category, fragments, left + right, start)
    return (3, 0, 0, start)


def rank_slot_starts(staff_member, day, service_duration, starts, *,
                     threshold_minutes=DEFAULT_THRESHOLD_MINUTES,
                     gaps=None):
    """Return ``starts`` ranked gap-first (module docstring).

    ``service_duration`` is minutes, a timedelta, or a service-like
    object with ``total_minutes``. ``gaps`` may be supplied to avoid
    re-deriving them; otherwise :func:`find_gaps` computes them.
    """
    minutes = _duration_minutes(service_duration)
    if gaps is None:
        gaps = find_gaps(staff_member, day,
                         threshold_minutes=threshold_minutes)
    return sorted(
        starts,
        key=lambda s: score_slot(s, minutes, gaps,
                                 threshold_minutes=threshold_minutes),
    )


# Readable alias matching the task's phrasing.
rank_slots = rank_slot_starts


def desk_slot_starts(staff_member, day, service_duration, *,
                     step_minutes=15,
                     threshold_minutes=DEFAULT_THRESHOLD_MINUTES):
    """Desk door: discrete candidate starts for one staff member,
    in the same ranked order online booking returns.

    Candidates step every ``step_minutes`` from each free interval
    of :func:`bookings.availability.available_slots` (no online
    toggle filter — the desk may book any active staff member),
    then are ranked by :func:`rank_slot_starts`.
    """
    if staff_member is None or not getattr(staff_member, "active", False):
        return []
    salon = getattr(staff_member, "salon", None)
    if salon is None:
        return []
    minutes = _duration_minutes(service_duration)
    duration = timedelta(minutes=minutes)
    step = timedelta(minutes=step_minutes)
    if step_minutes <= 0:
        raise ValueError("step_minutes must be positive")
    starts = []
    for entry in _availability(salon, day, online_only=False):
        if entry.staff_member_id != staff_member.pk:
            continue
        for interval in entry.intervals:
            start = interval.start
            while start + duration <= interval.end:
                starts.append(start)
                start += step
    return rank_slot_starts(
        staff_member, day, minutes, sorted(set(starts)),
        threshold_minutes=threshold_minutes)
