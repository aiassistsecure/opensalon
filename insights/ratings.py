"""Ratings summary: review averages from recorded review responses.

Backend only — no views, templates, or UI. Nothing here is stored:
every figure is computed read-only from ``messaging.ReviewRequest``
rows, the one source of truth for review responses (REP-1). A row
carries ``review_rating`` / ``review_url`` only once a response has
been recorded; both stay null until then, so unrated rows never
count toward the average and never appear in the recent list.

Scope and ordering:

* A salon's reviews are the requests whose ``sale`` belongs to
  that salon (``ReviewRequest.sale`` → ``checkout.Sale.salon``) —
  the same direct-link discipline as the other insights modules;
  no client or appointment heuristic invents a link.
* Ratings are the salon's cumulative reputation, not range
  accounting, so this summary is deliberately NOT date-windowed
  (contrast :mod:`insights.services`, which is).
* "Most recent" is by ``updated_at`` — the moment the response
  was recorded on the row — newest first, ``id`` breaking ties.

Read-only aggregation over data ``salon_data`` already exports
and imports (``ReviewRequest`` incl. rating/url), so this module
adds no salon-entered data and needs no export section.
"""
from dataclasses import dataclass
from decimal import Decimal

from django.db.models import Avg, Count

from messaging.models import ReviewRequest

__all__ = [
    "RatingReview",
    "RatingsSummary",
    "ratings_summary",
    "get_ratings_summary",
]

RECENT_LIMIT = 5


@dataclass(frozen=True)
class RatingReview:
    """One rated review response, most recent first in the summary."""

    rating: int
    review_url: str
    channel: str
    client: object
    responded_at: object

    @property
    def review_rating(self):
        return self.rating


@dataclass(frozen=True)
class RatingsSummary:
    """Average rating + recent rated reviews for one salon."""

    average: Decimal | None
    rated_count: int
    recent: tuple

    @property
    def has_ratings(self):
        return self.rated_count > 0

    @property
    def recent_reviews(self):
        return self.recent


def ratings_summary(salon, *, recent_limit=RECENT_LIMIT):
    """Average over non-null ratings + the most recent rated rows.

    Returns a :class:`RatingsSummary`; with no rated rows the
    average is ``None`` and ``recent`` is empty (the panel's clean
    empty state), never a fabricated zero.
    """
    rated = ReviewRequest.objects.filter(
        sale__salon=salon, review_rating__isnull=False
    )
    aggregate = rated.aggregate(avg=Avg("review_rating"), n=Count("id"))
    average = aggregate["avg"]
    if average is not None:
        average = Decimal(str(average)).quantize(Decimal("0.1"))
    recent = tuple(
        RatingReview(
            rating=row.review_rating,
            review_url=row.review_url,
            channel=row.get_channel_display(),
            client=row.client,
            responded_at=row.updated_at,
        )
        for row in rated.select_related("client").order_by(
            "-updated_at", "-id"
        )[:recent_limit]
    )
    return RatingsSummary(
        average=average, rated_count=aggregate["n"] or 0, recent=recent
    )


get_ratings_summary = ratings_summary
