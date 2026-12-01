"""Provider-agnostic tender auto-match for cashup (Money Autopilot II).

This generalises the amount/time matching pattern first built for
one deferred tender's reconciler — exact amount,
external record at or after the payment was recorded and within a
window of that moment, oldest first on both sides, one record
settles exactly one payment, the match stamps the payment with
the external reference — across ALL tenders.

The inputs are recorded data only: the salon's own ``Payment``
rows for a period, and a list of externally-recorded tender
records (tender type, amount, timestamp, reference) supplied by
the caller — from a settlement file, a terminal report, or any
adapter's read feed. This module never initiates a payment,
never talks to a provider, and names no provider: tenders are
the core ``Payment.Method`` slugs and a reference is the opaque
string core already stores on ``Payment.provider_reference``.

Two passes, mirroring the deferred-tender reconciler's shape:

- :func:`propose_tender_matches` is read-only. It returns a
  :class:`TenderMatchReport`: the proposed matches, the payments
  no external record claimed, and the external records no payment
  claimed. The two unmatched lists are the cashup report's raw
  material — money recorded on one side only, named for a human,
  never silently dropped.
- :func:`apply_tender_matches` runs the same proposal and stamps
  each matched payment's ``provider_reference`` with the external
  record's reference. Stamping only: it changes no status and
  settles no sale — a pending deferred tender's sale finalisation
  stays with that tender's own reconcile flow, because what
  settlement means beyond the reference differs per tender.

A payment is a candidate only while it carries no reference yet
and is ``PENDING`` or ``COMPLETED``: refunded and failed payments
moved no money to match, and an already-stamped payment is never
re-matched. An external reference matches at most one payment,
even if the caller's list repeats it.
"""
import datetime
from dataclasses import dataclass, field
from decimal import Decimal

from django.conf import settings
from django.db import transaction

from .models import Payment

DEFAULT_MATCH_WINDOW_MINUTES = 30

_CANDIDATE_STATUSES = (Payment.Status.PENDING, Payment.Status.COMPLETED)


@dataclass(frozen=True)
class ExternalTenderRecord:
    """One externally-recorded tender total, as the caller read it.

    ``tender`` is a core ``Payment.Method`` slug, ``amount`` the
    exact Decimal total, ``occurred_at`` when the external system
    recorded it, and ``reference`` the opaque identifier that
    system knows the record by — the value stamped onto a matched
    payment's ``provider_reference``.
    """

    reference: str
    tender: str
    amount: Decimal
    occurred_at: datetime.datetime


@dataclass
class TenderMatchReport:
    """The outcome of one matching pass."""

    matched: list = field(default_factory=list)  # [(Payment, ExternalTenderRecord)]
    unmatched_payments: list = field(default_factory=list)  # [Payment]
    unmatched_records: list = field(default_factory=list)  # [ExternalTenderRecord]


def _match_window(window):
    if window is not None:
        return window
    minutes = getattr(
        settings,
        "OPENSALON_TENDER_MATCH_WINDOW_MINUTES",
        DEFAULT_MATCH_WINDOW_MINUTES,
    )
    return datetime.timedelta(minutes=int(minutes))


def _validate_record(record):
    if not record.reference:
        raise ValueError("an external tender record needs a reference")
    if record.tender not in Payment.Method.values:
        raise ValueError(f"unknown tender type: {record.tender!r}")
    if record.amount is None or Decimal(record.amount) <= 0:
        raise ValueError("an external tender record needs a positive amount")
    if record.occurred_at is None:
        raise ValueError("an external tender record needs a timestamp")


def _candidates(salon, since, until):
    payments = Payment.objects.filter(
        sale__salon=salon,
        status__in=_CANDIDATE_STATUSES,
        provider_reference="",
    )
    if since is not None:
        payments = payments.filter(created_at__gte=since)
    if until is not None:
        payments = payments.filter(created_at__lte=until)
    return list(payments.order_by("created_at", "id"))


def propose_tender_matches(salon, records, since=None, until=None, window=None):
    """Propose amount+time matches between payments and records.

    Read-only: records nothing and stamps nothing. A record
    matches a payment only when the tender type and exact amount
    agree and the record occurred at or after the payment was
    recorded and within ``window`` of that moment (default: the
    ``OPENSALON_TENDER_MATCH_WINDOW_MINUTES`` setting, else 30
    minutes — the same default the deferred-tender reconciler uses). Records are
    considered oldest first and payments oldest first, so when
    the same amount appears twice, the older payment matches
    first and one record matches exactly one payment.
    """
    if salon is None:
        raise ValueError("tender matching needs a salon")
    records = list(records or [])
    for record in records:
        _validate_record(record)
    window = _match_window(window)
    pool = _candidates(salon, since, until)
    ordered = sorted(records, key=lambda r: (r.occurred_at, r.reference))
    report = TenderMatchReport()
    used_references = set()
    for record in ordered:
        if record.reference in used_references:
            report.unmatched_records.append(record)
            continue
        match = next(
            (
                payment
                for payment in pool
                if payment.method == record.tender
                and payment.amount == record.amount
                and payment.created_at <= record.occurred_at
                <= payment.created_at + window
            ),
            None,
        )
        if match is None:
            report.unmatched_records.append(record)
            continue
        used_references.add(record.reference)
        pool.remove(match)
        report.matched.append((match, record))
    report.unmatched_payments = pool
    return report


def apply_tender_matches(salon, records, since=None, until=None, window=None):
    """Propose matches and stamp each matched payment's reference.

    The only write is ``provider_reference`` on matched payments,
    set to the external record's reference, in one transaction.
    Returns the same :class:`TenderMatchReport` the proposal
    produced, so the caller can surface the unmatched sides for
    the cashup report.
    """
    report = propose_tender_matches(
        salon, records, since=since, until=until, window=window
    )
    with transaction.atomic():
        for payment, record in report.matched:
            payment.provider_reference = record.reference
            payment.save(update_fields=["provider_reference", "updated_at"])
    return report


def unmatched_for_cashup(salon, records, since, until, window=None):
    """The cashup view of a matching pass over [``since``, ``until``].

    Returns the :class:`TenderMatchReport` for the period; its
    ``unmatched_records`` are external money no payment claimed
    and its ``unmatched_payments`` are recorded payments no
    external record accounted for. Read-only, like the proposal
    it wraps.
    """
    if since is None or until is None:
        raise ValueError("a cashup unmatched report needs a period")
    if until < since:
        raise ValueError("cashup period end must not be before its start")
    return propose_tender_matches(
        salon, records, since=since, until=until, window=window
    )
