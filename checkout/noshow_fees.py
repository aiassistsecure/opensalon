"""Queue no-show / late-cancel fees for human review (NSF-1).

NEVER charges: this module only computes a proposed amount from
the salon's :class:`~checkout.models.NoShowFeePolicy` and records
a pending :class:`~checkout.models.FeeReviewEntry`. Approving,
waiving, or reducing is NSF-2; charging is out of scope entirely.
"""
from decimal import Decimal

from django.utils import timezone

from checkout.models import FeeReviewEntry, NoShowFeePolicy
from saloncore.models import ServicePrice

__all__ = ["appointment_total", "queue_fee_for_appointment"]


def appointment_total(appointment):
    """Service total for an appointment: desk price override, else
    the active price-book price for its staff member's level, else 0."""
    if appointment is None:
        return Decimal("0.00")
    if appointment.price_override is not None:
        return Decimal(appointment.price_override)
    if appointment.service_id is None:
        return Decimal("0.00")
    level_id = getattr(appointment.staff_member, "staff_level_id", None)
    if level_id is None:
        return Decimal("0.00")
    row = ServicePrice.objects.filter(
        service_id=appointment.service_id, staff_level_id=level_id,
        active=True).first()
    return Decimal(row.amount) if row is not None else Decimal("0.00")


def queue_fee_for_appointment(appointment, fee_type=None, *, at=None):
    """Create (or return the existing) pending fee review entry.

    ``fee_type`` is inferred when omitted: ``no_show`` from a
    no-show appointment, ``late_cancel`` from a cancelled one.
    Returns ``None`` -- creating nothing -- when the appointment
    does not qualify (wrong status, cancellation outside the
    policy cutoff), the policy disables that fee, or the computed
    fee is zero. Idempotent: an existing pending entry for the
    same appointment + fee type is returned, never duplicated.
    """
    if appointment is None or appointment.client_id is None:
        return None
    at = at or timezone.now()
    if fee_type is None:
        from bookings.models import Appointment
        if appointment.status == Appointment.Status.NO_SHOW:
            fee_type = FeeReviewEntry.FeeType.NO_SHOW
        elif appointment.status == Appointment.Status.CANCELLED:
            fee_type = FeeReviewEntry.FeeType.LATE_CANCEL
        else:
            return None
    salon = appointment.client.salon
    policy = NoShowFeePolicy.for_salon(salon)
    if not policy.is_enabled(fee_type):
        return None
    if fee_type == FeeReviewEntry.FeeType.LATE_CANCEL:
        if not policy.is_late_cancel(appointment.start, at):
            return None
    existing = FeeReviewEntry.objects.filter(
        appointment=appointment, fee_type=fee_type,
        status=FeeReviewEntry.Status.PENDING).first()
    if existing is not None:
        return existing
    total = appointment_total(appointment)
    amount = policy.fee_for(fee_type, total)
    if amount <= 0:
        return None
    return FeeReviewEntry.objects.create(
        salon=salon, client=appointment.client, appointment=appointment,
        fee_type=fee_type, service_total=total, proposed_amount=amount)
