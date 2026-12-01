"""Post-checkout review requests (REP-1).

After a checkout sale completes, ask its client for a review —
once per sale per channel, and only on a channel the client has
opted in to on their client record (``email_opt_in`` /
``sms_opt_in`` on ``clients.Client``, the one source of truth,
respected here exactly as reminders respect it). A non-opted-in
client is never sent anything: the attempt is recorded as a
``skipped_opt_out`` :class:`~messaging.models.ReviewRequest` row.

Transport reuses the existing seams only: email through Django's
standard mail framework (the salon's own ``EMAIL_*`` SMTP
settings / ``DEFAULT_FROM_EMAIL``), SMS through the configured
provider-agnostic adapter (``messaging.adapters``). No vendor
API, SDK, or name appears here.

Idempotency: the (sale, channel) unique constraint plus a
read-first check mean completing the same sale twice returns the
existing tracking row and never sends twice.
"""
from django.core.mail import send_mail
from django.utils import timezone

from checkout.models import Sale

from .adapters import get_sms_adapter
from .models import ReviewRequest

_OPT_IN_FIELD = {
    ReviewRequest.Channel.EMAIL: "email_opt_in",
    ReviewRequest.Channel.SMS: "sms_opt_in",
}


def review_text(sale):
    """Plain-text review-request body for ``sale``."""
    return (
        f"Thank you for visiting {sale.salon}. "
        "We would love your review of your recent visit."
    )


def _appointment_for(sale):
    item = sale.items.filter(appointment__isnull=False).first()
    return item.appointment if item else None


def send_review_request(sale, channel=ReviewRequest.Channel.EMAIL,
                        adapter=None):
    """Send (or record skipping) the review request for ``sale``.

    Returns the :class:`ReviewRequest` tracking row, or ``None``
    when the sale has no client to ask. Raises ``ValueError`` for
    an unsaved/non-completed sale or an unknown channel. A repeat
    call for the same (sale, channel) returns the existing row
    without sending again.
    """
    if channel not in ReviewRequest.Channel.values:
        raise ValueError(f"unknown review request channel: {channel!r}")
    if not isinstance(sale, Sale) or sale.pk is None:
        raise ValueError("review request needs a saved Sale instance.")
    if sale.status != Sale.Status.COMPLETED:
        raise ValueError("review requests follow a completed sale only.")
    existing = ReviewRequest.objects.filter(
        sale=sale, channel=channel).first()
    if existing is not None:
        return existing
    client = sale.client
    if client is None:
        return None
    row = ReviewRequest.objects.create(
        sale=sale, client=client, channel=channel,
        appointment=_appointment_for(sale),
        status=ReviewRequest.Status.QUEUED,
    )
    if not getattr(client, _OPT_IN_FIELD[channel]):
        row.status = ReviewRequest.Status.SKIPPED_OPT_OUT
        row.detail = "not_opted_in"
        row.save(update_fields=["status", "detail", "updated_at"])
        return row
    if channel == ReviewRequest.Channel.EMAIL:
        _send_email(row, client)
    else:
        _send_sms(row, client, adapter)
    return row


def _mark(row, status, detail=""):
    row.status = status
    row.detail = detail or ""
    if status == ReviewRequest.Status.SENT:
        row.sent_at = timezone.now()
    row.save(update_fields=["status", "detail", "sent_at", "updated_at"])


def _send_email(row, client):
    if not client.email:
        _mark(row, ReviewRequest.Status.FAILED, "missing_email")
        return
    try:
        sent = send_mail(
            subject="How was your visit?",
            message=review_text(row.sale),
            from_email=None,  # Django uses DEFAULT_FROM_EMAIL
            recipient_list=[client.email],
        )
    except Exception as exc:  # post-checkout path must not crash checkout
        _mark(row, ReviewRequest.Status.FAILED, str(exc)[:200])
        return
    if sent:
        _mark(row, ReviewRequest.Status.SENT)
    else:
        _mark(row, ReviewRequest.Status.FAILED, "send_failed")


def _send_sms(row, client, adapter):
    if not client.phone:
        _mark(row, ReviewRequest.Status.FAILED, "missing_phone")
        return
    adapter = adapter or get_sms_adapter()
    try:
        result = adapter.send_sms(client.phone, review_text(row.sale))
    except Exception as exc:
        _mark(row, ReviewRequest.Status.FAILED, str(exc)[:200])
        return
    if result.success:
        _mark(row, ReviewRequest.Status.SENT, result.reference)
    else:
        _mark(row, ReviewRequest.Status.FAILED,
              result.message or result.status)


def send_review_requests(sale, channels=None, adapter=None):
    """Send review requests on ``channels`` (default: email + SMS).

    Returns the list of tracking rows (one per channel attempted).
    """
    channels = channels or (
        ReviewRequest.Channel.EMAIL, ReviewRequest.Channel.SMS)
    rows = []
    for channel in channels:
        row = send_review_request(sale, channel=channel, adapter=adapter)
        if row is not None:
            rows.append(row)
    return rows
