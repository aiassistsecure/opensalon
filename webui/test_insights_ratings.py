"""Insights page ratings panel: beside the revenue overview."""
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from checkout.models import Sale, SaleItem
from clients.models import Client as SalonClient
from messaging.models import ReviewRequest
from saloncore.models import Salon


class InsightsRatingsPanelTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.salon = Salon.objects.create(
            name="Mint", timezone="America/New_York")
        self.url = reverse("webui:insights")
        self.guest = SalonClient.objects.create(
            salon=self.salon, first_name="Krystal")
        sale = Sale.objects.create(
            salon=self.salon, client=self.guest,
            status=Sale.Status.COMPLETED, completed_at=timezone.now())
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.SERVICE, description="Cut",
            quantity=1, unit_price=Decimal("65.00"))
        self.sale = sale

    def _rate(self, rating, channel):
        sale = Sale.objects.create(
            salon=self.salon, client=self.guest,
            status=Sale.Status.COMPLETED, completed_at=timezone.now())
        return ReviewRequest.objects.create(
            sale=sale, client=self.guest, channel=channel,
            status=ReviewRequest.Status.SENT, review_rating=rating)

    def test_panel_renders_beside_revenue_overview(self):
        self._rate(5, "email")
        self._rate(4, "sms")
        html = self.client.get(self.url).content.decode()
        # revenue overview and ratings panel both on the page
        self.assertIn("Overview — the range", html)
        self.assertIn("$65", html)
        self.assertIn("Ratings", html)
        self.assertIn("4.5 / 5", html)
        self.assertIn("2 rated reviews", html)

    def test_panel_empty_state_without_rated_reviews(self):
        ReviewRequest.objects.create(
            sale=self.sale, client=self.guest, channel="email",
            status=ReviewRequest.Status.SENT)
        html = self.client.get(self.url).content.decode()
        self.assertIn("Ratings", html)
        self.assertIn("No rated reviews yet", html)
        self.assertNotIn("/ 5", html.split("No rated reviews yet")[0]
                         .split("Ratings")[-1])
