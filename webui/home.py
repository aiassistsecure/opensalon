"""Today's operating figures, in the salon's local time."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from django.db.models import Min
from django.shortcuts import render
from django.utils import timezone

from bookings.availability import _merge, _subtract, _tz
from bookings.daybook import appointment_service_label, day_appointments, load_day_appointments
from bookings.models import Appointment, Break, WaitlistEntry
from checkout.cashup import compute_tender_totals
from team.models import RosterPattern, ShiftOverride, StaffMember
from .views import _amount_for, _first_salon, _fmt_time, _money_label, _price_lookup, current_member


def _chair_time(salon, members, appointments, start, end, now):
    """Union booked minutes inside working shifts, excluding breaks from capacity."""
    shifts = defaultdict(list)
    for row in RosterPattern.objects.filter(staff_member__in=members, weekday=now.weekday(), active=True):
        shifts[row.staff_member_id].append((row.start_time, row.end_time))
    for row in ShiftOverride.objects.filter(staff_member__in=members, date=now.date()):
        shifts[row.staff_member_id] = [] if row.is_off else [(row.start_time, row.end_time)]
    breaks = defaultdict(list)
    for row in Break.objects.filter(staff_member__in=members, start__lt=end, end__gt=start):
        breaks[row.staff_member_id].append((row.start, row.end))
    bookings = defaultdict(list)
    for row in appointments:
        bookings[row.staff_member_id].append((row.start, row.end))

    capacity = free = timedelta()
    openings = []
    rostered = 0
    # Offer starts on the next five-minute desk slot.
    earliest = now.replace(second=0, microsecond=0)
    if earliest < now:
        earliest += timedelta(minutes=1)
    earliest += timedelta(minutes=(-earliest.minute) % 5)
    for member in members:
        windows = _merge([(datetime.combine(now.date(), a, now.tzinfo),
                           datetime.combine(now.date(), b, now.tzinfo)) for a, b in shifts[member.pk]])
        rostered += bool(windows)
        work = _subtract(windows, _merge(breaks[member.pk]))
        capacity += sum((b - a for a, b in work), timedelta())
        for a, b in _subtract(work, _merge(bookings[member.pk])):
            free += b - a
            slot = max(a, earliest)
            minutes = (b - slot) // timedelta(minutes=1)
            if minutes >= 45:
                openings.append((slot, member.pk, member, minutes))
    opening = None
    if openings:
        slot, _, member, minutes = min(openings)
        slot = slot.astimezone(now.tzinfo)
        opening = dict(member=member, minutes=minutes, time=slot.strftime("%H:%M"), label=_fmt_time(slot.time()))
    utilization = round(100 * (capacity - free) / capacity) if capacity else None
    return rostered, utilization, opening


def dashboard(request):
    account = current_member(request)
    salon = account.salon if account else _first_salon()
    ctx = {"nav_key": "home", "salon": salon}
    if salon is None:
        return render(request, "webui/home.html", ctx)
    now = timezone.now().astimezone(_tz(salon))
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    members = list(StaffMember.objects.filter(salon=salon, active=True))
    rows = load_day_appointments(day_appointments(members, start, end).exclude(status=Appointment.Status.NO_SHOW))
    rostered, utilization, opening = _chair_time(salon, members, rows, start, end, now)
    rows = [row for row in rows if row.start >= start]
    prices, base = _price_lookup(salon)
    amounts = [_amount_for(row, prices, base) for row in rows]
    counts = Counter(row.status for row in rows)
    firsts = (Appointment.objects.filter(client_id__in={r.client_id for r in rows})
              .exclude(status__in=["cancelled", "no_show"]).values("client_id").annotate(first=Min("start")))
    arrivals = [{
        "id": r.pk, "name": str(r.client), "time": _fmt_time(r.start.astimezone(now.tzinfo).time()),
        "service": appointment_service_label(r),
        "stylist": r.staff_member.display_name,
    } for r in rows if r.end > now and r.status in ("booked", "confirmed")]
    ctx.update(
        day=now.date(), as_of=_fmt_time(now.time()), appointments=len(rows), rostered=rostered,
        arrivals=arrivals[:6], opening=opening, utilization=utilization,
        projected=_money_label(sum((a for a in amounts if a is not None), Decimal(0))),
        unpriced=amounts.count(None),
        collected=_money_label(sum(compute_tender_totals(salon, start, now).values(), Decimal(0))),
        new_guests=sum(start <= row["first"] < end for row in firsts),
        to_confirm=counts["booked"], completed=counts["completed"],
        arrived=counts["arrived"], in_service=counts["in_service"],
        waitlist=WaitlistEntry.objects.filter(salon=salon, target_date=now.date(),
                                              status__in=["waiting", "offered"]).count(),
    )
    return render(request, "webui/home.html", ctx)
