"""Gap Filler candidate engine (GF-1).

Pure service module — no views, no UI, nothing stored, and
NOTHING IS EVER SENT. This module produces *drafted offers* for
desk review only: it imports no send path, no adapter, and no
provider code of any kind (provider-agnostic by construction).
A human at the desk decides whether, and how, to contact anyone.

Question answered: given a gap in one stylist's day (from
:func:`bookings.gaps.find_gaps`), which of that stylist's clients
are due or lapsed and could plausibly fill it?

Eligibility (all derived from ``bookings.Appointment``, the one
source of truth):

* The client has at least one *completed* visit with THIS stylist
  on or before the gap's day. Cancelled / no-show / merely booked
  appointments are not visits.
* That last completed visit is at least ``rebook_interval_days``
  (default 42) before the gap's day — the client is due.
* The client has no future booking: no non-cancelled appointment
  starting at or after the gap's start, with any stylist.
* The client opted in to at least one contact channel
  (``sms_opt_in`` / ``email_opt_in`` on the client record, the
  standing opt-in source of truth). Drafts are only drafted for
  channels the client opted in to.
* When the last visit's service is known and its duration exceeds
  the gap, the client is skipped — the visit would not fit.

Ranking: most overdue first (days past the rebook interval),
then most prior visits with this stylist, then client id.
``score`` is exactly the overdue-days count, so the ordering is
explainable at the desk.

No models are added, so there is no salon-entered data and no
salon_data export/import section is needed.
"""
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from django.db.models import Count, Exists, Max, OuterRef, Q

from bookings.gaps import find_gaps
from bookings.models import Appointment

__all__ = [
    "DEFAULT_REBOOK_INTERVAL_DAYS",
    "GapOffer",
    "candidates_for_gap",
    "candidates_for_day",
    "draft_offer_text",
]

DEFAULT_REBOOK_INTERVAL_DAYS = 42


@dataclass(frozen=True)
class GapOffer:
    """One drafted (never sent) gap-filler offer."""

    client: object
    gap: object
    last_visit: datetime = None
    days_since_last_visit: int = 0
    overdue_days: int = 0
    visits_with_stylist: int = 0
    last_service_name: str = ""
    channel: str = ""  # "sms" | "email" — an opted-in channel only
    draft_text: str = ""

    @property
    def client_id(self):
        return self.client.pk if self.client else None

    @property
    def score(self):
        return self.overdue_days

    def as_dict(self):
        return {
            "client_id": self.client_id,
            "gap": self.gap.as_dict() if self.gap else None,
            "last_visit": self.last_visit.isoformat() if self.last_visit else None,
            "days_since_last_visit": self.days_since_last_visit,
            "overdue_days": self.overdue_days,
            "visits_with_stylist": self.visits_with_stylist,
            "last_service_name": self.last_service_name,
            "channel": self.channel,
            "draft_text": self.draft_text,
            "status": "draft",  # drafts only — never sent by this module
        }


def draft_offer_text(client, staff_member, gap, service_name=""):
    """Plain-text draft offer for desk review. Never sent here."""
    salon = staff_member.salon
    when = gap.start.strftime("%A %B %-d") if gap.start else "soon"
    clock = gap.start.strftime("%-I:%M %p") if gap.start else ""
    service = f" for your {service_name}" if service_name else ""
    return (
        f"Hi {client.first_name}, it's {salon.name}. "
        f"{staff_member.display_name} has an opening on {when} at {clock}"
        f"{service}. Would you like us to hold it for you? "
        f"Reply to book — no obligation."
    )


def _gap_bounds(gap, staff_member):
    """(day_start, gap_start) datetimes for eligibility cutoffs."""
    start = gap.start
    tz = start.tzinfo
    day_start = datetime.combine(start.date(), time.min, tzinfo=tz)
    return day_start, start


def candidates_for_gap(staff_member, gap, *,
                       rebook_interval_days=DEFAULT_REBOOK_INTERVAL_DAYS,
                       limit=10):
    """Ranked drafted offers for one ``gap`` of ``staff_member``.

    ``gap`` is a :class:`bookings.gaps.Gap`. Returns a list of
    :class:`GapOffer` (drafts only), most overdue first.
    """
    if staff_member is None or gap is None or gap.start is None:
        return []
    if isinstance(rebook_interval_days, bool) or rebook_interval_days < 0:
        raise ValueError("rebook_interval_days must be >= 0")
    salon = staff_member.salon
    day_start, gap_start = _gap_bounds(gap, staff_member)
    due_cutoff = day_start - timedelta(days=rebook_interval_days)

    future_qs = Appointment.objects.filter(
        client=OuterRef("pk"), start__gte=gap_start,
    ).exclude(status=Appointment.Status.CANCELLED)
    clients = (
        salon.clients.filter(active=True)
        .filter(Q(sms_opt_in=True) | Q(email_opt_in=True))
        .annotate(_last=Max("appointments__start", filter=Q(
            appointments__status=Appointment.Status.COMPLETED,
            appointments__staff_member=staff_member,
            appointments__start__lt=day_start + timedelta(days=1),
        )))
        .annotate(_visits=Count("appointments", filter=Q(
            appointments__status=Appointment.Status.COMPLETED,
            appointments__staff_member=staff_member,
        )))
        .annotate(_future=Exists(future_qs))
        .filter(_last__isnull=False, _last__lte=due_cutoff, _future=False)
    )
    offers = []
    for client in clients:
        last_appt = (
            Appointment.objects.filter(
                client=client, staff_member=staff_member,
                status=Appointment.Status.COMPLETED,
            ).order_by("-start", "-pk").first()
        )
        service_name, minutes = "", 0
        if last_appt is not None:
            service_name = (
                last_appt.service.name if last_appt.service
                else last_appt.service_name or ""
            )
            if last_appt.service is not None:
                minutes = last_appt.service.total_minutes or 0
        if minutes and gap.duration_minutes and minutes > gap.duration_minutes:
            continue  # their usual visit would not fit this gap
        days_since = (gap.start.date() - client._last.date()).days
        channel = "sms" if client.sms_opt_in else "email"
        offers.append(GapOffer(
            client=client, gap=gap, last_visit=client._last,
            days_since_last_visit=days_since,
            overdue_days=days_since - rebook_interval_days,
            visits_with_stylist=client._visits,
            last_service_name=service_name, channel=channel,
            draft_text=draft_offer_text(client, staff_member, gap, service_name),
        ))
    offers.sort(key=lambda o: (-o.overdue_days, -o.visits_with_stylist,
                               o.client_id))
    return offers[:limit] if limit else offers


def candidates_for_day(staff_member, day, *,
                       rebook_interval_days=DEFAULT_REBOOK_INTERVAL_DAYS,
                       threshold_minutes=None, limit_per_gap=10):
    """Drafted offers for every gap in ``staff_member``'s ``day``.

    Returns a list of ``(gap, [GapOffer, ...])`` in gap start order,
    using :func:`bookings.gaps.find_gaps` for the gaps.
    """
    kwargs = {}
    if threshold_minutes is not None:
        kwargs["threshold_minutes"] = threshold_minutes
    return [
        (gap, candidates_for_gap(
            staff_member, gap,
            rebook_interval_days=rebook_interval_days,
            limit=limit_per_gap))
        for gap in find_gaps(staff_member, day, **kwargs)
    ]
