"""Rewind pages (RW-1): read-only as-of day book + restore stub.

Kept out of ``webui.views`` so the rewind surface is one new
module: a GET that renders the day book as recorded at a past
timestamp (see :mod:`bookings.rewind` for what that can honestly
mean), and a POST-only restore-confirm stub that records intent
and performs NO restore.
"""
import datetime

from django.http import HttpResponseBadRequest
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_POST

from bookings.availability import _tz
from bookings.rewind import parse_as_of, record_restore_intent, rewind_view
from saloncore.models import Salon


def _salon_day_asof(request):
    salon = Salon.objects.order_by("id").first()
    tz = _tz(salon) if salon is not None else timezone.get_current_timezone()
    today = timezone.now().astimezone(tz).date()
    try:
        day = datetime.date.fromisoformat(request.GET.get("date", "") or request.POST.get("date", ""))
    except ValueError:
        day = today
    as_of = parse_as_of(request.GET.get("as_of", "") or request.POST.get("as_of", ""), tz)
    return salon, tz, day, as_of


def rewind_day_book(request):
    """GET: the day book for ?date= as of ?as_of=, read-only."""
    salon, tz, day, as_of = _salon_day_asof(request)
    view = rewind_view(salon, day, as_of) if salon is not None else None
    changed = (
        {e.appointment_id for e in view.entries if e.changed_since}
        if view is not None else set()
    )
    columns = []
    if view is not None:
        for column in view.columns:
            blocks = [
                {
                    "block": block,
                    "changed_since": block.appointment_id in changed,
                }
                for block in column.blocks
            ]
            columns.append({"column": column, "blocks": blocks})
    return render(request, "webui/rewind.html", {
        "nav_key": "daybook",
        "salon": salon,
        "day": day,
        "as_of": as_of,
        "as_of_input": as_of.astimezone(tz).strftime("%Y-%m-%dT%H:%M"),
        "columns": columns,
        "changed_count": view.changed_count if view is not None else 0,
        "limitation": view.limitation if view is not None else "",
    })


@require_POST
def rewind_restore_confirm(request):
    """POST stub: confirm records intent; nothing is restored.

    Without an explicit ``confirm=yes`` the request is refused
    and nothing is recorded. With it, one RewindRestoreRequest
    row is written and the page states plainly that no restore
    was performed and the book is unchanged.
    """
    if request.POST.get("confirm") != "yes":
        return HttpResponseBadRequest(
            "Restore intent not recorded: confirmation is required."
        )
    salon, tz, day, as_of = _salon_day_asof(request)
    if salon is None:
        return HttpResponseBadRequest("No salon to rewind.")
    record_restore_intent(salon, day, as_of)
    return render(request, "webui/rewind_restore_done.html", {
        "nav_key": "daybook",
        "salon": salon,
        "day": day,
        "as_of": as_of,
    })
