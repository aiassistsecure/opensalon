"""Signed reschedule/cancel link tokens (SSR-1): issue/verify/consume.

Pure service module — no views, no UI (guest-facing pages are
SSR-2). A token is a high-entropy random string; only its SHA-256
hash is stored (see :class:`bookings.models.SignedLinkToken`), so
verification is a hash lookup and the raw value exists only in the
link handed to the guest and in the return value of
:func:`issue_token`.

Rules enforced here, in one place:

- a token is bound to ONE appointment and ONE scope
  (``reschedule`` or ``cancel``) — presenting it for another
  appointment or the other purpose is rejected;
- a token expires (default 72 hours, configurable via the
  ``OPENSALON_SIGNED_LINK_TTL_HOURS`` setting or the ``ttl``
  argument to :func:`issue_token`);
- a token is single-use: :func:`consume_token` stamps it used and
  any later verify/consume is rejected;
- a token can be revoked by the desk at any time before use.
"""
import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from bookings.models import SignedLinkToken

DEFAULT_TTL_HOURS = 72


def _ttl(ttl):
    if ttl is not None:
        return ttl
    hours = getattr(settings, "OPENSALON_SIGNED_LINK_TTL_HOURS",
                    DEFAULT_TTL_HOURS)
    return timedelta(hours=hours)


def hash_token(raw_token):
    """SHA-256 hex digest of a raw token — the only stored form."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def issue_token(appointment, scope, *, ttl=None):
    """Issue a fresh token for ``appointment`` + ``scope``.

    Returns ``(record, raw_token)``. The raw token is returned
    exactly once, here — it is never stored. Raises
    ``ValidationError`` for an unknown scope.
    """
    if scope not in SignedLinkToken.Scope.values:
        raise ValidationError(f"Unknown signed-link scope: {scope!r}.")
    raw_token = secrets.token_urlsafe(32)
    record = SignedLinkToken.objects.create(
        appointment=appointment,
        scope=scope,
        token_hash=hash_token(raw_token),
        expires_at=timezone.now() + _ttl(ttl),
    )
    return record, raw_token


def _lookup(raw_token):
    try:
        return SignedLinkToken.objects.get(token_hash=hash_token(raw_token))
    except (SignedLinkToken.DoesNotExist, AttributeError, TypeError):
        raise ValidationError("This link is not valid.")


def verify_token(raw_token, appointment, scope):
    """Return the token record if ``raw_token`` is currently usable
    for ``appointment`` + ``scope``; raise ``ValidationError``
    otherwise (unknown token, wrong appointment, wrong scope,
    revoked, already used, or expired). Writes nothing.
    """
    record = _lookup(raw_token)
    if record.appointment_id != appointment.pk:
        raise ValidationError(
            "This link was issued for a different appointment."
        )
    if record.scope != scope:
        raise ValidationError(
            "This link cannot be used for that action."
        )
    if record.revoked_at is not None:
        raise ValidationError("This link has been revoked.")
    if record.used_at is not None:
        raise ValidationError("This link has already been used.")
    if record.is_expired:
        raise ValidationError("This link has expired.")
    return record


@transaction.atomic
def consume_token(raw_token, appointment, scope):
    """Verify and burn a token: stamps ``used_at`` so it can never
    be used again, and returns the record. Raises the same
    ``ValidationError``\\ s as :func:`verify_token`.
    """
    record = verify_token(raw_token, appointment, scope)
    record.used_at = timezone.now()
    record.save(update_fields=["used_at"])
    return record


def revoke_token(record):
    """Revoke an unused token (e.g. the desk re-issues a link).

    Idempotent for an already-revoked token; raises
    ``ValidationError`` if the token was already used — history is
    not rewritten.
    """
    if record.used_at is not None:
        raise ValidationError("A used token cannot be revoked.")
    if record.revoked_at is None:
        record.revoked_at = timezone.now()
        record.save(update_fields=["revoked_at"])
    return record
