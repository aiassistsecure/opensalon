"""MA-1: per-client no-show risk score + deposit policy suggestion.

Premium core, repo-shaped and provider-agnostic: pure arithmetic
over a client's own appointment history. Nothing is stored, nothing
is applied, and nothing is ever charged from here — the output is a
*suggestion* the desk may accept or ignore.

Home: ``bookings``, not ``checkout`` — the no-show data (the
``Appointment`` outcomes) and the sibling no-show services
(:mod:`bookings.noshow`, :mod:`bookings.noshow_rate`) live here.
The deposit side reuses the EXISTING settings,
:class:`checkout.models.DepositPolicy` (DEP-2: ``for_salon``,
default percent mode at 25%), imported lazily like
:mod:`bookings.daybook` does. No parallel deposit config exists.

Formula (deterministic, documented)
-----------------------------------
Each past outcome carries a badness weight:

* ``completed``            -> 0.00 (the guest showed up)
* ``cancelled`` in window  -> 0.15 (cancelled before the start —
  an "early" cancellation, the salon could re-fill the slot)
* ``cancelled`` late       -> 0.60 (cancelled at/after the start;
  same late rule as :mod:`bookings.noshow_rate`:
  ``updated_at >= start`` for a cancelled appointment)
* ``no_show``              -> 1.00

``score = (weighted_bad + NEUTRAL_SCORE * PRIOR_WEIGHT)
         / (weighted_total + PRIOR_WEIGHT)``

with ``NEUTRAL_SCORE = 0.25`` and ``PRIOR_WEIGHT = 4``. The prior
is a smoothing pseudo-history: a client with no history scores
exactly the neutral 0.25, a thin history is pulled toward neutral,
and a long history speaks for itself. The score is always in
``[0.0, 1.0]``.

Recency: :func:`score_events` weights each event by
``0.5 ** (age_days / 180)`` (180-day half-life) before applying the
same formula, so a recent no-show counts far more than an old one.
:func:`score_counts` is the unweighted (all weights 1) form.

Deposit suggestion bands (suggestions only)
-------------------------------------------
* ``low``      score < 0.20          -> suggest no deposit
  (``DepositPolicy.Kind.NONE``).
* ``standard`` 0.20 <= score < 0.45  -> suggest the salon's own
  existing policy, unchanged.
* ``elevated`` 0.45 <= score < 0.70  -> suggest double the salon's
  policy: percent doubled (capped at 100), flat doubled, the
  policy default (percent 25 -> 50) when the salon's kind is
  ``none``, full prepay stays full prepay.
* ``high``     score >= 0.70         -> suggest full prepayment.

A suggestion is an unsaved value object. It never writes a
``DepositPolicy``, never sets an appointment's deposit fields,
and never charges anyone.
"""
from dataclasses import dataclass
from datetime import datetime

from django.utils import timezone

from bookings.models import Appointment

__all__ = [
    "NEUTRAL_SCORE", "PRIOR_WEIGHT", "RECENCY_HALF_LIFE_DAYS",
    "WEIGHT_COMPLETED", "WEIGHT_CANCELLED_IN_WINDOW",
    "WEIGHT_LATE_CANCEL", "WEIGHT_NO_SHOW",
    "Band", "HistoryCounts", "HistoryEvent", "RiskAssessment",
    "DepositSuggestion", "score_counts", "score_events",
    "band_for_score", "suggest_deposit", "client_no_show_risk",
]

NEUTRAL_SCORE = 0.25
PRIOR_WEIGHT = 4.0
RECENCY_HALF_LIFE_DAYS = 180.0

WEIGHT_COMPLETED = 0.0
WEIGHT_CANCELLED_IN_WINDOW = 0.15
WEIGHT_LATE_CANCEL = 0.60
WEIGHT_NO_SHOW = 1.0

_WEIGHTS = {
    "completed": WEIGHT_COMPLETED,
    "cancelled_in_window": WEIGHT_CANCELLED_IN_WINDOW,
    "late_cancel": WEIGHT_LATE_CANCEL,
    "no_show": WEIGHT_NO_SHOW,
}


class Band:
    LOW = "low"
    STANDARD = "standard"
    ELEVATED = "elevated"
    HIGH = "high"


@dataclass(frozen=True)
class HistoryCounts:
    """Outcome counts for one client (the pure-function input)."""
    completed: int = 0
    cancelled_in_window: int = 0
    late_cancels: int = 0
    no_shows: int = 0

    @property
    def total(self):
        return (self.completed + self.cancelled_in_window
                + self.late_cancels + self.no_shows)


@dataclass(frozen=True)
class HistoryEvent:
    """One past outcome: a kind key from ``_WEIGHTS`` + when it was."""
    kind: str
    occurred_at: datetime


def _smoothed(weighted_bad, weighted_total):
    return ((weighted_bad + NEUTRAL_SCORE * PRIOR_WEIGHT)
            / (weighted_total + PRIOR_WEIGHT))


def score_counts(counts):
    """No-show risk in ``[0.0, 1.0]`` from :class:`HistoryCounts`.

    No history at all returns exactly :data:`NEUTRAL_SCORE`.
    """
    bad = (WEIGHT_CANCELLED_IN_WINDOW * counts.cancelled_in_window
           + WEIGHT_LATE_CANCEL * counts.late_cancels
           + WEIGHT_NO_SHOW * counts.no_shows)
    return _smoothed(bad, float(counts.total))


def score_events(events, now=None):
    """Recency-weighted score from an iterable of HistoryEvent."""
    now = now or timezone.now()
    bad = total = 0.0
    for event in events:
        if event.kind not in _WEIGHTS:
            raise ValueError(f"unknown history event kind: {event.kind!r}")
        age_days = max(0.0, (now - event.occurred_at).total_seconds() / 86400)
        weight = 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS)
        total += weight
        bad += weight * _WEIGHTS[event.kind]
    return _smoothed(bad, total)


def band_for_score(score):
    if score < 0.20:
        return Band.LOW
    if score < 0.45:
        return Band.STANDARD
    if score < 0.70:
        return Band.ELEVATED
    return Band.HIGH


@dataclass(frozen=True)
class DepositSuggestion:
    """A suggested deposit posture. Advisory only; never applied."""
    band: str
    score: float
    kind: str            # a DepositPolicy.Kind value
    value: object        # Decimal percent/flat value for kind
    policy_kind: str     # the salon policy's own kind, for context
    policy_value: object
    rationale: str

    def as_dict(self):
        return {
            "band": self.band, "score": self.score,
            "suggested_kind": self.kind,
            "suggested_value": self.value,
            "policy_kind": self.policy_kind,
            "policy_value": self.policy_value,
            "rationale": self.rationale, "suggestion_only": True,
        }


def suggest_deposit(score, policy):
    """Map ``score`` to a deposit suggestion against ``policy``.

    ``policy`` is the salon's effective
    :class:`checkout.models.DepositPolicy` (see
    ``DepositPolicy.for_salon``). It is read, never mutated or
    saved; the elevated band's arithmetic is derived from its
    kind/value (or the class defaults when its kind is ``none``).
    """
    from checkout.models import DepositPolicy

    band = band_for_score(score)
    kind, value = policy.kind, policy.value
    if band == Band.LOW:
        kind, value = DepositPolicy.Kind.NONE, policy.value
        why = "Reliable history: suggest no deposit for this client."
    elif band == Band.STANDARD:
        why = "Typical risk: suggest the salon's own deposit policy."
    elif band == Band.ELEVATED:
        if policy.kind == DepositPolicy.Kind.FULL_PREPAY:
            why = "Elevated risk: salon policy is already full prepay."
        elif policy.kind == DepositPolicy.Kind.NONE:
            kind = DepositPolicy.Kind.PERCENT
            value = min(DepositPolicy.DEFAULT_VALUE * 2, 100)
            why = "Elevated risk: salon takes no deposit; suggest double the default percent."
        elif policy.kind == DepositPolicy.Kind.PERCENT:
            value = min(policy.value * 2, 100)
            why = "Elevated risk: suggest double the salon's percent."
        else:  # FLAT
            value = policy.value * 2
            why = "Elevated risk: suggest double the salon's flat amount."
    else:
        kind = DepositPolicy.Kind.FULL_PREPAY
        why = "High no-show risk: suggest full prepayment."
    return DepositSuggestion(
        band=band, score=score, kind=kind, value=value,
        policy_kind=policy.kind, policy_value=policy.value,
        rationale=why)


@dataclass(frozen=True)
class RiskAssessment:
    client_id: object
    counts: HistoryCounts
    score: float
    band: str
    suggestion: DepositSuggestion

    def as_dict(self):
        return {
            "client_id": self.client_id,
            "completed": self.counts.completed,
            "cancelled_in_window": self.counts.cancelled_in_window,
            "late_cancels": self.counts.late_cancels,
            "no_shows": self.counts.no_shows,
            "score": self.score, "band": self.band,
            "suggestion": self.suggestion.as_dict(),
        }


def _classify(appointment):
    """Outcome kind for one appointment, or None if not an outcome."""
    status = appointment.status
    if status == Appointment.Status.COMPLETED:
        return "completed"
    if status == Appointment.Status.NO_SHOW:
        return "no_show"
    if status == Appointment.Status.CANCELLED:
        # Same late rule as bookings.noshow_rate.
        if appointment.updated_at and appointment.updated_at >= appointment.start:
            return "late_cancel"
        return "cancelled_in_window"
    return None


def client_no_show_risk(client, now=None):
    """Assess one client from their stored appointment history.

    Recency-weighted via each outcome appointment's ``start``.
    The deposit suggestion is built from the salon's existing
    ``DepositPolicy.for_salon(client.salon)``. Read-only.
    """
    from checkout.models import DepositPolicy

    now = now or timezone.now()
    events = []
    tally = {"completed": 0, "cancelled_in_window": 0,
             "late_cancels": 0, "no_shows": 0}
    key_for = {"completed": "completed", "no_show": "no_shows",
               "late_cancel": "late_cancels",
               "cancelled_in_window": "cancelled_in_window"}
    for appt in Appointment.objects.filter(client=client):
        kind = _classify(appt)
        if kind is None:
            continue
        events.append(HistoryEvent(kind=kind, occurred_at=appt.start))
        tally[key_for[kind]] += 1
    counts = HistoryCounts(**tally)
    score = score_events(events, now=now)
    suggestion = suggest_deposit(
        score, DepositPolicy.for_salon(client.salon))
    return RiskAssessment(
        client_id=client.pk, counts=counts, score=score,
        band=band_for_score(score), suggestion=suggestion)
