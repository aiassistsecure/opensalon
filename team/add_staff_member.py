"""Single-staff-member creation service for the team app.

Backend only -- no views, templates, or UI. Today
``StaffMember`` rows arrive only via bulk import
(``import_staff``) or a webui ``objects.create`` that
re-implements level/PIN/email handling in the view. This is
the validated single-record write path: one member in one
salon from a display name, an optional staff level, the
per-staff online-booking toggle, optional email / PIN, and
an ``active`` flag (default active, mirroring
``saloncore.add_service`` / ``catalog.add_product``).

Rules (this service is the single source of truth): the
name is non-blank, at most the field length, stored stripped
(never truncated); a given ``staff_level`` must be saved and
belong to the SAME salon (cross-salon refused);
``online_bookable`` must be a real boolean; a non-blank
``email`` must be valid and not already name another ACTIVE
member's account (case-insensitive -- sign-in is email+PIN,
as in webui); a non-blank ``pin`` must be 4 to 8 digits (the
webui rule) and unique within the salon, matching the
model's ``uniq_staff_pin_per_salon`` constraint (same PIN in
another salon is fine; blank PIN/email are exempt).
Capabilities and roster stay the existing ``set_*``
services'/commands' job, untouched. An optional
``daily_service_goal`` (the member's daily service-revenue
goal for the goal-gated payroll rule in
``bookings.payroll_report``) may be given; omitted, the model
default ($300) applies. A given goal must be a finite,
non-negative amount within the field's capacity and is stored
quantised to cents. Optional per-stylist payroll rate
overrides (``payroll_commission_rate`` /
``payroll_fallback_hourly_rate``, Mark 2026-11-30) may also
be given; omitted, the member inherits the salon-wide
``Salon.payroll_*`` rates (the fields store null). A given
commission rate must be a finite fraction between 0 and 1
and is stored quantised to 4 decimal places; a given hourly
rate must be a finite, non-negative amount within the
field's capacity, stored quantised to cents.
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import transaction

from saloncore.models import Salon, StaffLevel
from team.models import StaffMember

__all__ = ["add_staff_member", "validate_add_staff_member"]

_NAME_LIMIT = StaffMember._meta.get_field("display_name").max_length
_PIN_LIMIT = StaffMember._meta.get_field("pin").max_length
_EMAIL_LIMIT = StaffMember._meta.get_field("email").max_length
_GOAL_FIELD = StaffMember._meta.get_field("daily_service_goal")
_GOAL_LIMIT = (
    Decimal(10) ** (_GOAL_FIELD.max_digits - _GOAL_FIELD.decimal_places)
    - Decimal("0.01")
)
_HOURLY_FIELD = StaffMember._meta.get_field("payroll_fallback_hourly_rate")
_HOURLY_LIMIT = (
    Decimal(10) ** (_HOURLY_FIELD.max_digits - _HOURLY_FIELD.decimal_places)
    - Decimal("0.01")
)
_CENT = Decimal("0.01")
_RATE_QUANTUM = Decimal("0.0001")


def _clean_salon(salon):
    if not isinstance(salon, Salon) or salon.pk is None:
        raise ValueError("salon must be a saved Salon instance")
    return salon


def _clean_display_name(display_name):
    if not isinstance(display_name, str) or not display_name.strip():
        raise ValueError("display_name must not be blank")
    text = display_name.strip()
    if len(text) > _NAME_LIMIT:
        raise ValueError(
            f"display_name exceeds {_NAME_LIMIT} characters")
    return text


def _clean_staff_level(salon, staff_level):
    if staff_level is None:
        return None
    if not isinstance(staff_level, StaffLevel) or staff_level.pk is None:
        raise ValueError("staff_level must be a saved StaffLevel instance")
    if staff_level.salon_id != salon.pk:
        raise ValueError(
            f"staff_level {staff_level.pk} does not belong to "
            f"salon {salon.pk}")
    return staff_level


def _clean_email(salon, email):
    if email is None:
        return ""
    if not isinstance(email, str):
        raise ValueError("email must be a string")
    text = email.strip()
    if not text:
        return ""
    if len(text) > _EMAIL_LIMIT:
        raise ValueError(f"email exceeds {_EMAIL_LIMIT} characters")
    try:
        validate_email(text)
    except DjangoValidationError:
        raise ValueError(f"email {text!r} is not a valid address") from None
    if StaffMember.objects.filter(
            email__iexact=text, active=True).exclude(
            email="").exists():
        raise ValueError(
            f"email {text!r} is already used by another staff member")
    return text


def _clean_pin(salon, pin):
    if pin is None:
        return ""
    if isinstance(pin, bool) or not isinstance(pin, (str, int)):
        raise ValueError("pin must be a string of digits")
    text = str(pin).strip()
    if not text:
        return ""
    if not text.isdigit() or not 4 <= len(text) <= _PIN_LIMIT:
        raise ValueError(f"pin must be 4 to {_PIN_LIMIT} digits")
    if StaffMember.objects.filter(salon=salon, pin=text).exists():
        raise ValueError(
            f"pin is already used by another staff member in "
            f"salon {salon.pk}")
    return text


def _clean_active(active):
    if not isinstance(active, bool):
        raise ValueError("active must be a boolean")
    return active


def _clean_daily_service_goal(value):
    if isinstance(value, bool) or not isinstance(
            value, (int, float, str, Decimal)):
        raise ValueError("daily_service_goal must be a number")
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(
            f"daily_service_goal {value!r} is not a number") from None
    if amount.is_nan() or amount.is_infinite():
        raise ValueError("daily_service_goal must be finite")
    if amount < 0:
        raise ValueError("daily_service_goal must not be negative")
    if amount > _GOAL_LIMIT:
        raise ValueError(
            f"daily_service_goal exceeds {_GOAL_LIMIT}")
    return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


def _clean_payroll_commission_rate(value):
    if isinstance(value, bool) or not isinstance(
            value, (int, float, str, Decimal)):
        raise ValueError("payroll_commission_rate must be a number")
    try:
        rate = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(
            f"payroll_commission_rate {value!r} is not a number") from None
    if rate.is_nan() or rate.is_infinite():
        raise ValueError("payroll_commission_rate must be finite")
    if rate < 0 or rate > 1:
        raise ValueError(
            "payroll_commission_rate must be between 0 and 1")
    return rate.quantize(_RATE_QUANTUM, rounding=ROUND_HALF_UP)


def _clean_payroll_fallback_hourly_rate(value):
    if isinstance(value, bool) or not isinstance(
            value, (int, float, str, Decimal)):
        raise ValueError(
            "payroll_fallback_hourly_rate must be a number")
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(
            f"payroll_fallback_hourly_rate {value!r} is not a "
            "number") from None
    if amount.is_nan() or amount.is_infinite():
        raise ValueError("payroll_fallback_hourly_rate must be finite")
    if amount < 0:
        raise ValueError(
            "payroll_fallback_hourly_rate must not be negative")
    if amount > _HOURLY_LIMIT:
        raise ValueError(
            f"payroll_fallback_hourly_rate exceeds {_HOURLY_LIMIT}")
    return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


def validate_add_staff_member(salon, display_name, staff_level=None,
                              online_bookable=True, email="", pin="",
                              active=True, daily_service_goal=None,
                              payroll_commission_rate=None,
                              payroll_fallback_hourly_rate=None):
    """Validate an ``add_staff_member`` call, writing nothing.

    Returns the cleaned fields the writer would store (keys
    ``salon``, ``display_name``, ``staff_level``,
    ``online_bookable``, ``email``, ``pin``, ``active``, plus
    ``daily_service_goal`` and the ``payroll_*`` rate
    overrides when given) and
    raises the same ``ValueError`` the writer would. Safe for
    ``--dry-run`` on every backend (including NEDB, where a
    rolled-back transaction does not undo writes).
    """
    salon = _clean_salon(salon)
    if not isinstance(online_bookable, bool):
        raise ValueError("online_bookable must be a boolean")
    cleaned = dict(
        salon=salon, display_name=_clean_display_name(display_name),
        staff_level=_clean_staff_level(salon, staff_level),
        online_bookable=online_bookable,
        email=_clean_email(salon, email), pin=_clean_pin(salon, pin),
        active=_clean_active(active))
    if daily_service_goal is not None:
        cleaned["daily_service_goal"] = _clean_daily_service_goal(
            daily_service_goal)
    if payroll_commission_rate is not None:
        cleaned["payroll_commission_rate"] = _clean_payroll_commission_rate(
            payroll_commission_rate)
    if payroll_fallback_hourly_rate is not None:
        cleaned["payroll_fallback_hourly_rate"] = (
            _clean_payroll_fallback_hourly_rate(
                payroll_fallback_hourly_rate))
    return cleaned


def add_staff_member(salon, display_name, staff_level=None,
                     online_bookable=True, email="", pin="",
                     active=True, daily_service_goal=None,
                     payroll_commission_rate=None,
                     payroll_fallback_hourly_rate=None):
    """Create one staff member in ``salon`` and return it.
    Raises ``ValueError`` -- creating nothing -- on any rule
    in the module docstring."""
    with transaction.atomic():
        cleaned = validate_add_staff_member(
            salon, display_name, staff_level=staff_level,
            online_bookable=online_bookable, email=email, pin=pin,
            active=active, daily_service_goal=daily_service_goal,
            payroll_commission_rate=payroll_commission_rate,
            payroll_fallback_hourly_rate=payroll_fallback_hourly_rate)
        return StaffMember.objects.create(**cleaned)
