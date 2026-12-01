from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from bookings.models import Appointment, Break
from checkout.models import Payment, Sale
from clients.models import Client
from .tests import WebuiTestBase


class HomeTests(WebuiTestBase):
    def test_live_metrics_and_opening(self):
        self.salon.timezone = "America/New_York"
        self.salon.save()
        # 10 AM local, Monday. The recurring roster is 9–5.
        now = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        guest = Client.objects.create(salon=self.salon, first_name="New", last_name="Guest")

        def book(client, minutes, status, price=None):
            start = now + timedelta(minutes=minutes)
            return Appointment.objects.create(
                client=client, staff_member=self.member, service=self.service,
                start=start, end=start + timedelta(hours=1), status=status, price_override=price,
            )

        book(self.person, -1440, "completed")
        book(self.person, 0, "confirmed", 50)
        book(guest, 30, "booked")
        book(guest, 120, "cancelled")
        book(guest, 180, "no_show")
        Break.objects.create(staff_member=self.member, start=now + timedelta(hours=2),
                             end=now + timedelta(hours=3))
        sale = Sale.objects.create(salon=self.salon)
        with patch("django.utils.timezone.now", return_value=now):
            Payment.objects.create(sale=sale, amount="42.50", status="completed")
            Payment.objects.create(sale=sale, amount="100", status="pending")
            response = self.client.get("/home/")
        ctx = response.context
        self.assertEqual(ctx["appointments"], 2)
        self.assertEqual(ctx["projected"], "$135")
        self.assertEqual(ctx["collected"], "$42.50")
        self.assertEqual(ctx["new_guests"], 1)
        self.assertEqual(ctx["utilization"], 21)
        self.assertEqual(ctx["opening"]["time"], "13:00")
        self.assertEqual(ctx["to_confirm"], 1)
        self.assertEqual(len(ctx["arrivals"]), 2)
