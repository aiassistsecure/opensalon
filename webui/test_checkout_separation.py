"""Check-in and checkout are separate doors (founder, 2026-11-02,
re-asserted 2026-11-03: "check in still connects to check out").

The plumbing was separated first — a status flip never settles a
visit — but the rail still stacked one big gradient Checkout
button directly under the Check In button, offered from the
moment of booking. That is the connection the desk felt. The
law then: the rail's till exists only once the visit is IN
SERVICE, in its own Till section behind a divider.

Mark's ruling, 2026-11-30, supersedes the gating, not the
separation: "I should be able to checkout a guest after they've
been checked in — or anytime really — sometimes they prepay."
The till door now stands for every status whose visit can
legally settle — booked, confirmed, arrived, in service — still
in its own Till section, still a separate step from check-in:
a status flip never settles, and the endpoint still refuses a
visit holding a completed or no-show appointment. Completed
and no-show cards carry no till.

Mark's ruling, 2026-12-01, supersedes the completed half of
that: completing a service is the stylist's signal to the desk
— "hey, client's ready" — the guest walks to the counter to
pay. Complete must never block checkout: a completed service
carries the till and settles like any other, and what closes
a visit is a completed SALE, never the service status. The
endpoint's double-billing guard keys off sales accordingly.
No-show cards still carry no till.
"""
import datetime
from decimal import Decimal
from pathlib import Path

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from clients.models import Client as SalonClient
from saloncore.models import (
    Salon,
    Service,
    ServiceCategory,
    ServicePrice,
    StaffLevel,
)
from team.models import StaffMember

CHECKOUT_BTN = "data-checkout data-appt="


class RailSeparationTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.salon = Salon.objects.create(name="Mint", timezone="UTC")
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        level = StaffLevel.objects.create(salon=self.salon, name="Senior")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Dana", staff_level=level
        )
        self.service = Service.objects.create(
            category=category, name="Cut", service_minutes=60
        )
        ServicePrice.objects.create(
            service=self.service, staff_level=level, amount=Decimal("50.00")
        )
        self.guest = SalonClient.objects.create(
            salon=self.salon, first_name="Robin", last_name="Guest"
        )
        self.daybook_url = reverse("webui:daybook")

    def _book(self, status):
        start = timezone.now().replace(
            hour=10, minute=0, second=0, microsecond=0
        )
        return Appointment.objects.create(
            client=self.guest,
            staff_member=self.staff,
            service=self.service,
            service_name="Cut",
            start=start,
            end=start + datetime.timedelta(hours=1),
            status=status,
        )

    def _page(self):
        return self.client.get(self.daybook_url).content.decode()

    def test_booked_rail_offers_checkout_prepay(self):
        self._book("booked")
        page = self._page()
        self.assertIn(CHECKOUT_BTN, page)
        self.assertIn("Checkout · $50", page)

    def test_confirmed_rail_offers_checkout(self):
        self._book("confirmed")
        self.assertIn(CHECKOUT_BTN, self._page())

    def test_arrived_rail_offers_checkout(self):
        self._book("arrived")
        self.assertIn(CHECKOUT_BTN, self._page())

    def test_in_service_rail_has_the_till(self):
        self._book("in_service")
        page = self._page()
        self.assertIn(CHECKOUT_BTN, page)
        self.assertIn("rail-till", page)
        self.assertIn("Checkout · $50", page)

    def test_completed_rail_offers_checkout(self):
        # Mark, 2026-12-01: complete means the guest is at the
        # counter ready to pay — the till door stands.
        self._book("completed")
        page = self._page()
        self.assertIn(CHECKOUT_BTN, page)
        self.assertIn("Checkout · $50", page)

    def test_no_show_rail_has_no_checkout_button(self):
        self._book("no_show")
        self.assertNotIn(CHECKOUT_BTN, self._page())


class RailSeparationJsTests(TestCase):
    def setUp(self):
        root = Path(__file__).parent
        self.js = (root / "static" / "webui" / "webui.js").read_text()
        self.main_html = (
            root / "templates" / "webui" / "_daybook_main.html"
        ).read_text()

    def test_client_rail_offers_checkout_to_settleable_statuses(self):
        # The client rail mirrors the server rail's door: the
        # settleable set (booked / confirmed / arrived /
        # in_service / completed) plus a priced stack, nothing
        # else. Completed joined the set on Mark's 2026-12-01
        # ruling: complete is the "client's ready" signal.
        self.assertIn("SETTLEABLE_STATUSES[d.status] && d.stack_price_label", self.js)
        self.assertIn(
            "booked: true, confirmed: true, arrived: true, in_service: true",
            self.js,
        )
        self.assertIn("completed: true", self.js)
        self.assertNotIn('d.status === "in_service" && d.stack_price_label', self.js)
        self.assertIn("rail-till", self.js)

    def test_no_click_can_climb_to_a_checkout_that_is_not_there(self):
        # The toggle bug: the rail handler matched a bare
        # [data-checkout], and closest() climbed from the
        # check-in toggle to the page layout, which carried
        # the checkout endpoint under the same attribute name
        # — so a check-in click "found" a checkout button and
        # launched the modal with no appointment named. The
        # match now names the button itself, and the endpoint
        # lives under its own attribute.
        self.assertIn('closest("button[data-checkout]")', self.js)
        self.assertNotIn('closest("[data-checkout]")', self.js)
        self.assertIn("layout.dataset.checkoutUrl", self.js)
        self.assertNotIn("layout.dataset.checkout,", self.js)
        self.assertIn("data-checkout-url=", self.main_html)
        self.assertNotIn('data-checkout="', self.main_html)


class CompletedServiceCheckoutTests(TestCase):
    """Mark's law, 2026-12-01: complete service means the
    client is ready for checkout — the stylist lets the desk
    know, the client walks to the counter. Completing a
    service must never block its own checkout; only a
    completed sale closes a visit."""

    def setUp(self):
        self.client = Client()
        self.salon = Salon.objects.create(name="Mint", timezone="UTC")
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        level = StaffLevel.objects.create(salon=self.salon, name="Senior")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Dana", staff_level=level
        )
        self.service = Service.objects.create(
            category=category, name="Cut", service_minutes=60
        )
        ServicePrice.objects.create(
            service=self.service, staff_level=level, amount=Decimal("50.00")
        )
        self.guest = SalonClient.objects.create(
            salon=self.salon, first_name="Robin", last_name="Guest"
        )
        self.checkout_url = reverse("webui:daybook_checkout")

    def _book(self, status, hour=10):
        start = timezone.now().replace(
            hour=hour, minute=0, second=0, microsecond=0
        )
        return Appointment.objects.create(
            client=self.guest,
            staff_member=self.staff,
            service=self.service,
            service_name="Cut",
            start=start,
            end=start + datetime.timedelta(hours=1),
            status=status,
        )

    def _post(self, payload):
        import json

        return self.client.post(
            self.checkout_url,
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_completed_service_settles(self):
        appt = self._book("completed")
        response = self._post(
            {"appointment_id": appt.pk, "method": "cash", "products": []}
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["total"], "50.00")

    def test_completed_service_on_a_completed_sale_still_refuses(self):
        # The visit closes with a SALE, not a status: once a
        # completed sale bills the service, a second checkout
        # is double-billing and refuses exactly as before.
        appt = self._book("completed")
        first = self._post(
            {"appointment_id": appt.pk, "method": "cash", "products": []}
        )
        self.assertEqual(first.status_code, 200)
        second = self._post(
            {"appointment_id": appt.pk, "method": "cash", "products": []}
        )
        self.assertEqual(second.status_code, 400)
        self.assertEqual(
            second.json()["error"],
            "service is already on a completed sale",
        )

    def test_completed_service_joins_a_visit_as_an_added_line(self):
        # Her color is complete, her cut is still in service:
        # the desk adds the finished line to the same ticket.
        booked = self._book("in_service", hour=11)
        finished = self._book("completed", hour=10)
        response = self._post(
            {
                "appointment_id": booked.pk,
                "method": "cash",
                "products": [],
                "additional_appointment_ids": [finished.pk],
            }
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], "100.00")
