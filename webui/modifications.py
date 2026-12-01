"""On-demand admin editing of a single Daybook entry."""
from datetime import datetime, timedelta, timezone as dt_timezone

from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from bookings.availability import _tz
from bookings.lifecycle import RESCHEDULABLE_STATUSES, cancel_appointment
from bookings.models import Appointment, Break
from saloncore.models import Service
from team.models import StaffMember
from .views import _first_salon


class ScheduleForm(forms.Form):
    date = forms.DateField(input_formats=["%Y-%m-%d"])
    time = forms.TimeField(input_formats=["%H:%M"])
    minutes = forms.IntegerField(min_value=1, max_value=1440)
    staff = forms.IntegerField(min_value=1)
    service = forms.IntegerField(min_value=1, required=False)


@never_cache
@require_http_methods(["GET", "POST"])
@transaction.atomic
def appointment_modifications(request):
    if not (request.user.is_active and request.user.is_staff
            and request.user.has_perm("bookings.change_appointment")):
        return JsonResponse({"error": "Appointment change permission is required."}, status=403)
    salon = _first_salon()
    params = request.POST if request.method == "POST" else request.GET
    try:
        pk = int(params.get("id", ""))
    except ValueError:
        return JsonResponse({"error": "Invalid appointment."}, status=400)
    rows = Appointment.objects.filter(pk=pk, staff_member__salon=salon)
    if request.method == "POST":
        rows = rows.select_for_update()
    appt = rows.first()
    if appt is None:
        return JsonResponse({"error": "Appointment no longer available."}, status=404)
    if appt.status not in RESCHEDULABLE_STATUSES:
        return JsonResponse({"error": "Only booked or confirmed appointments can be modified."}, status=409)
    tz = _tz(salon)
    local = appt.start.astimezone(tz)
    version = appt.updated_at.isoformat() if appt.updated_at else appt.start.isoformat()
    staff = StaffMember.objects.filter(salon=salon, active=True)
    services = Service.objects.filter(category__salon=salon, active=True)
    if request.method == "GET":
        return JsonResponse({
            "id": pk, "version": version, "client": str(appt.client),
            "serviceName": appt.service.name if appt.service_id else appt.service_name,
            "service": appt.service_id, "staff": appt.staff_member_id,
            "stylist": appt.staff_member.display_name,
            "date": local.date().isoformat(), "time": local.strftime("%H:%M"),
            "minutes": int((appt.end - appt.start).total_seconds() // 60),
            "members": list(staff.order_by("display_name").values_list("pk", "display_name")),
            "services": list(services.order_by("name").values_list("pk", "name")),
        })
    if params.get("version") != version:
        return JsonResponse({"error": "This appointment changed. Reopen Modifications to review it."}, status=409)
    action = params.get("action")
    if action == "cancel":
        cancel_appointment(appt)
        return JsonResponse({"date": local.date().isoformat()})
    if action not in ("edit", "move"):
        return JsonResponse({"error": "Unknown action."}, status=400)
    form = ScheduleForm(params)
    if not form.is_valid():
        return JsonResponse({"error": "; ".join(f"{k}: {v[0]}" for k, v in form.errors.items())}, status=400)
    data = form.cleaned_data
    member = staff.filter(pk=data["staff"]).first()
    if member is None:
        return JsonResponse({"error": "Choose an active stylist."}, status=400)
    fields = ["start", "end", "staff_member", "updated_at"]
    if action == "edit" and data["service"] != appt.service_id:
        service = services.filter(pk=data["service"]).first()
        if service is None:
            return JsonResponse({"error": "Choose an active service."}, status=400)
        appt.service, appt.service_name = service, service.name
        fields.extend(["service", "service_name"])
    try:
        with timezone.override(tz):
            start = forms.DateTimeField().clean(datetime.combine(data["date"], data["time"]))
        duration = (appt.end - appt.start if action == "move"
                    else timedelta(minutes=data["minutes"]))
        end = start.astimezone(dt_timezone.utc) + duration
    except (ValidationError, OverflowError) as exc:
        message = " ".join(exc.messages) if isinstance(exc, ValidationError) else "Invalid time."
        return JsonResponse({"error": message}, status=400)
    # Desk staff can intentionally overlap services, even on an imported day
    # with no roster. Warn before allowing the same placement as a desk drag.
    if (start, end, member.pk) != (appt.start, appt.end, appt.staff_member_id):
        overlaps = dict(staff_member=member, start__lt=end, end__gt=start)
        busy = Appointment.objects.filter(**overlaps).exclude(pk=pk).exclude(
            status=Appointment.Status.CANCELLED)
        if params.get("allow_overlap") != "1" and (busy.exists() or Break.objects.filter(**overlaps).exists()):
            return JsonResponse({"overlap": True, "error": "This time overlaps another appointment or a break."}, status=409)
    appt.start, appt.end, appt.staff_member = start, end, member
    appt.save(update_fields=fields)
    return JsonResponse({"date": data["date"].isoformat()})
