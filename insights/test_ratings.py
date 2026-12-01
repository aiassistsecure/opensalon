"""Ratings summary: average + recent reviews from ReviewRequest rows."""
from decimal import Decimal

from django.test import TestCase

from checkout.models import Sale
from clients.models import Client
from insights.ratings import ratings_summary
from messaging.models import ReviewRequest
from saloncore.models import Salon


class RatingsSummaryTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint")
        self.other = Salon.objects.create(name="Elsewhere")
        self.client = Client.objects.create(
            salon=self.salon, first_name="Krystal")

    def _rated(self, rating, salon=None, channel="email", url=""):
        salon = salon or self.salon
        client = self.client if salon is self.salon else Client.objects.create(
            salon=salon, first_name="Other")
        sale = Sale.objects.create(
            salon=salon, client=client, status=Sale.Status.COMPLETED)
        return ReviewRequest.objects.create(
            sale=sale, client=client, channel=channel,
            status=ReviewRequest.Status.SENT,
            review_rating=rating, review_url=url)

    def _unrated(self):
        sale = Sale.objects.create(
            salon=self.salon, client=self.client,
            status=Sale.Status.COMPLETED)
        return ReviewRequest.objects.create(
            sale=sale, client=self.client, channel="sms",
            status=ReviewRequest.Status.SENT)

    def test_average_over_non_null_ratings_only(self):
        self._rated(5)
        self._rated(4, channel="sms")
        self._rated(4)
        self._unrated()
        summary = ratings_summary(self.salon)
        self.assertEqual(summary.rated_count, 3)
        self.assertEqual(summary.average, Decimal("4.3"))

    def test_other_salon_ratings_never_count(self):
        self._rated(1, salon=self.other)
        summary = ratings_summary(self.salon)
        self.assertEqual(summary.rated_count, 0)
        self.assertIsNone(summary.average)

    def test_recent_reviews_newest_first(self):
        self._rated(3)
        self._rated(5, channel="sms")
        newest = self._rated(4, url="https://reviews.example/9")
        summary = ratings_summary(self.salon)
        self.assertEqual([r.rating for r in summary.recent], [4, 5, 3])
        self.assertEqual(summary.recent[0].review_url,
                         "https://reviews.example/9")
        self.assertEqual(summary.recent[0].client, self.client)
        self.assertIsNotNone(newest)

    def test_empty_state_when_no_rated_rows(self):
        self._unrated()
        summary = ratings_summary(self.salon)
        self.assertIsNone(summary.average)
        self.assertEqual(summary.rated_count, 0)
        self.assertEqual(summary.recent, ())
        self.assertFalse(summary.has_ratings)
