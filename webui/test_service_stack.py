from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse

from bookings.models import Appointment
from checkout.models import Payment, Sale, SaleItem
from saloncore.models import Service, ServicePrice
from team.models import StaffMember

from .tests import WebuiTestBase


class ServiceStackReadAndCheckoutTests(WebuiTestBase):
    def setUp(self):
        super().setUp()
        self.treatment = Service.objects.create(
            category=self.service.category, name="Botanical Repair", service_minutes=20
        )
        self.extra_price = ServicePrice.objects.create(
            service=self.treatment, staff_level=self.member.staff_level, amount=Decimal("25.00")
        )
        self.start = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        self.appt = Appointment.objects.create(
            client=self.person, staff_member=self.member, service=self.service,
            start=self.start, end=self.start + timedelta(minutes=80), status="booked",
            price_override=Decimal("70.00"),
            additional_services=[{
                "service_id": self.treatment.pk, "service_name": self.treatment.name,
                "minutes": 20, "phases": [0, 20, 0, 0],
            }],
        )

    def test_home_and_daybook_display_one_visit_with_all_services(self):
        with patch("django.utils.timezone.now", return_value=self.start):
            response = self.client.get(reverse("webui:home"))
        self.assertEqual(response.context["appointments"], 1)
        self.assertEqual(response.context["projected"], "$95")
        self.assertIn(self.treatment.name, response.context["arrivals"][0]["service"])

        response = self.client.get(reverse("webui:daybook_fragment"), {"date": "2026-11-02"})
        self.assertContains(response, self.treatment.name)
        rail = response.context["rail_data"][self.appt.pk]
        self.assertEqual(rail["stack_price_label"], "$95")
        self.assertEqual(
            [(line["id"], line["price"]) for line in rail["stack"]],
            [(self.appt.pk, "70.00"), (f"{self.appt.pk}:1", "25.00")],
        )

    def _checkout(self, **fields):
        return self.client.post(
            reverse("webui:daybook_checkout"),
            {"appointment_id": self.appt.pk, "method": "cash", **fields},
            content_type="application/json",
        )

    def test_checkout_itemizes_stack_and_allocates_line_by_line(self):
        performer = StaffMember.objects.create(salon=self.salon, display_name="Other Stylist")
        key = f"{self.appt.pk}:1"
        response = self._checkout(
            line_discounts={key: {"mode": "amount", "value": "5.00"}},
            service_performers={key: performer.pk},
        )
        self.assertEqual(response.status_code, 200, response.content)
        sale = Sale.objects.get(pk=response.json()["sale_id"])
        lines = list(sale.items.order_by("pk"))
        self.assertEqual(
            [(line.service_id, line.appointment_id, line.performed_by_id,
              line.unit_price, line.discount_amount) for line in lines],
            [(self.service.pk, self.appt.pk, self.member.pk, Decimal("70"), Decimal("0")),
             (self.treatment.pk, self.appt.pk, performer.pk, Decimal("25"), Decimal("5"))],
        )
        self.assertEqual(sale.payments.get().amount, Decimal("90"))
        self.assertEqual(len(sale.receipt.lines), 2)
        self.assertEqual(self._checkout().status_code, 400)
        self.assertEqual(Sale.objects.count(), 1)
        self.assertEqual(SaleItem.objects.count(), 2)
        self.assertEqual(Payment.objects.count(), 1)

    def test_unpriced_extra_refuses_the_whole_sale_before_any_writes(self):
        self.extra_price.delete()
        response = self._checkout()
        self.assertEqual(response.status_code, 400)
        self.assertIn(self.treatment.name, response.json()["error"])
        self.assertFalse(Sale.objects.exists())

    def test_book_resize_and_replay_one_visit(self):
        day = "2026-11-03"
        data = {"client_id": self.person.pk, "staff_member_id": self.member.pk,
                "service_ids": [self.service.pk, self.treatment.pk], "date": day, "time": "10:00"}
        post = lambda url, payload: self.client.post(reverse("webui:" + url), payload, content_type="application/json")
        created = post("daybook_book", data)
        self.assertEqual(created.status_code, 200, created.content)
        pk = created.json()["appointment_id"]
        self.assertEqual(Appointment.objects.count(), 2)  # Includes the fixture's earlier visit.
        resize = {"appointment_id": pk, "date": day, "expected_start_minutes": 600,
                  "expected_end_minutes": 680, "end_minutes": 700}
        self.assertEqual(post("daybook_resize", resize).status_code, 200)
        self.assertEqual(post("daybook_resize", resize).status_code, 200)
        self.assertEqual(post("daybook_resize", dict(resize, end_minutes=690)).status_code, 409)
        op = dict(resize, id=pk, kind="resize", expected_end_minutes=700, end_minutes=670)
        self.assertTrue(post("daybook_apply", {"ops": [op]}).json()["results"][0]["ok"])
        visit = Appointment.objects.get(pk=pk)
        self.assertEqual(visit.end - visit.start, timedelta(minutes=70))
        self.assertEqual(visit.start.hour, 10)
        self.assertEqual(visit.additional_services[0]["service_id"], self.treatment.pk)
        self.assertEqual(post("daybook_resize", dict(resize, expected_end_minutes=670, end_minutes=650)).status_code, 400)
