"""Packages & memberships at the till, through the web surfaces.

Selling happens on the POS page (a package or membership line
on a one-line sale settled by the purchaser's tender); spending
a session happens inside day book checkout, where the bundle
is one more held-value tender beside deposits and gift cards;
a membership lands as the service line's recorded discount.
The holdings lookup shows the desk what a client holds before
checkout applies it.
"""
import datetime
import json as jsonlib
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from checkout.models import (
    ClientMembership,
    ClientPackage,
    MembershipTemplate,
    Package,
    PackageRedemption,
    Payment,
    Sale,
)
from checkout.packages import sell_membership, sell_package
from checkout.payments import CashProvider
from checkout.sales import complete_sale, create_sale
from clients.models import Client
from saloncore.models import (
    Salon,
    Service,
    ServiceCategory,
    ServicePrice,
    StaffLevel,
)
from team.models import RosterPattern, StaffMember


class PackagesTillWebBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint On The Avenue")
        self.level = StaffLevel.objects.create(name="Level 6", salon=self.salon)
        self.category = ServiceCategory.objects.create(
            name="Hair", salon=self.salon
        )
        self.service = Service.objects.create(
            name="Women's Haircut", category=self.category,
            service_minutes=60,
        )
        ServicePrice.objects.create(
            service=self.service, staff_level=self.level,
            amount=Decimal("85.00"),
        )
        self.member = StaffMember.objects.create(
            display_name="Maribel Gonzalez", salon=self.salon,
            staff_level=self.level,
        )
        # 2026-11-02 is a Monday.
        RosterPattern.objects.create(
            staff_member=self.member,
            weekday=RosterPattern.Weekday.MONDAY,
            start_time=datetime.time(9, 0),
            end_time=datetime.time(17, 0),
        )
        self.person = Client.objects.create(
            salon=self.salon, first_name="Kari", last_name="Zahorik",
        )
        self.package = Package.objects.create(
            salon=self.salon, name="Cut Five", service=self.service,
            sessions=5, price=Decimal("340.00"),
        )
        self.template = MembershipTemplate.objects.create(
            salon=self.salon, name="Member", price=Decimal("99.00"),
            duration_days=30, discount_percent=Decimal("20"),
        )

    def _make_appt(self, client=None):
        return Appointment.objects.create(
            client=client or self.person,
            staff_member=self.member,
            service=self.service,
            start=timezone.make_aware(
                datetime.datetime(2026, 11, 2, 10, 0)
            ),
            end=timezone.make_aware(
                datetime.datetime(2026, 11, 2, 11, 0)
            ),
            status="confirmed",
        )

    def _bundle(self, sessions=5, client=None):
        package = self.package
        if sessions != 5:
            package = Package.objects.create(
                salon=self.salon, name=f"Cut {sessions}",
                service=self.service, sessions=sessions,
                price=Decimal("85.00") * sessions,
            )
        sale = create_sale(self.salon, client=client or self.person)
        bundle = sell_package(sale, package, client or self.person)
        complete_sale(sale, CashProvider())
        return bundle

    def _membership(self, client=None):
        sale = create_sale(self.salon, client=client or self.person)
        membership = sell_membership(
            sale, self.template, client or self.person
        )
        complete_sale(sale, CashProvider())
        return membership

    def _post_checkout(self, appt, **payload):
        payload.setdefault("method", "cash")
        payload["appointment_id"] = appt.pk
        return self.client.post(
            reverse("webui:daybook_checkout"),
            data=jsonlib.dumps(payload),
            content_type="application/json",
        )


class PosSellTests(PackagesTillWebBase):
    def test_pos_sells_a_package_to_a_client(self):
        response = self.client.post(
            reverse("webui:pos"),
            {
                "action": "package_sale",
                "package": str(self.package.pk),
                "client": str(self.person.pk),
                "tender": "cash",
            },
        )
        self.assertEqual(response.status_code, 302)
        bundle = ClientPackage.objects.get(client=self.person)
        self.assertEqual(bundle.sessions_remaining(), 5)
        self.assertEqual(bundle.sale.status, Sale.Status.COMPLETED)
        page = self.client.get(reverse("webui:pos"))
        self.assertContains(page, "Cut Five")
        self.assertContains(page, "5 of 5 left")

    def test_pos_sells_a_membership_to_a_client(self):
        response = self.client.post(
            reverse("webui:pos"),
            {
                "action": "membership_sale",
                "template": str(self.template.pk),
                "client": str(self.person.pk),
                "tender": "external",
            },
        )
        self.assertEqual(response.status_code, 302)
        membership = ClientMembership.objects.get(client=self.person)
        self.assertTrue(membership.is_active())
        page = self.client.get(reverse("webui:pos"))
        self.assertContains(page, "Member")

    def test_pos_bad_package_sells_nothing(self):
        self.client.post(
            reverse("webui:pos"),
            {
                "action": "package_sale",
                "package": "99999",
                "client": str(self.person.pk),
                "tender": "cash",
            },
        )
        self.assertEqual(ClientPackage.objects.count(), 0)


class CheckoutPackageTests(PackagesTillWebBase):
    def test_session_settles_the_visit_alone(self):
        appt = self._make_appt()
        bundle = self._bundle()
        response = self._post_checkout(appt, client_package_id=bundle.pk)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["package_applied"], "85.00")
        self.assertEqual(data["amount_due"], "0.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        payments = list(sale.payments.all())
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0].method, Payment.Method.PACKAGE)
        redemption = PackageRedemption.objects.get()
        self.assertEqual(redemption.client_package, bundle)
        self.assertEqual(redemption.appointment, appt)
        bundle.refresh_from_db()
        self.assertEqual(bundle.sessions_remaining(), 4)
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.Status.COMPLETED)

    def test_exhausted_bundle_is_refused_cleanly(self):
        appt = self._make_appt()
        bundle = self._bundle(sessions=1)
        first = self._post_checkout(appt, client_package_id=bundle.pk)
        self.assertTrue(first.json()["ok"])
        appt2 = self._make_appt()
        response = self._post_checkout(appt2, client_package_id=bundle.pk)
        self.assertEqual(response.status_code, 400)
        self.assertIn("exhausted", response.json()["error"])
        self.assertEqual(PackageRedemption.objects.count(), 1)

    def test_other_clients_bundle_is_refused(self):
        other = Client.objects.create(
            salon=self.salon, first_name="Sam", last_name="Other"
        )
        bundle = self._bundle(client=other)
        appt = self._make_appt()
        response = self._post_checkout(appt, client_package_id=bundle.pk)
        self.assertEqual(response.status_code, 400)
        self.assertIn("different client", response.json()["error"])
        self.assertEqual(PackageRedemption.objects.count(), 0)

    def test_unknown_bundle_is_refused(self):
        appt = self._make_appt()
        response = self._post_checkout(appt, client_package_id=99999)
        self.assertEqual(response.status_code, 400)
        self.assertIn("no such package", response.json()["error"])


class CheckoutMembershipTests(PackagesTillWebBase):
    def test_membership_discounts_the_service_line(self):
        appt = self._make_appt()
        self._membership()
        response = self._post_checkout(appt, apply_membership=True)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["total"], "68.00")
        self.assertEqual(data["amount_due"], "68.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        line = sale.items.get()
        self.assertEqual(line.discount_amount, Decimal("17.00"))
        self.assertIn("membership", line.description)
        payment = sale.payments.get()
        self.assertEqual(payment.method, Payment.Method.CASH)
        self.assertEqual(payment.amount, Decimal("68.00"))

    def test_no_flag_no_discount(self):
        appt = self._make_appt()
        self._membership()
        response = self._post_checkout(appt)
        data = response.json()
        self.assertEqual(data["total"], "85.00")
        sale = Sale.objects.get(pk=data["sale_id"])
        self.assertEqual(
            sale.items.get().discount_amount, Decimal("0.00")
        )

    def test_membership_and_package_compose(self):
        appt = self._make_appt()
        self._membership()
        bundle = self._bundle()
        response = self._post_checkout(
            appt, apply_membership=True, client_package_id=bundle.pk
        )
        data = response.json()
        self.assertTrue(data["ok"])
        # The session settles the discounted line in full.
        self.assertEqual(data["package_applied"], "68.00")
        self.assertEqual(data["amount_due"], "0.00")
        self.assertEqual(PackageRedemption.objects.count(), 1)


class HoldingsLookupTests(PackagesTillWebBase):
    def test_lookup_reports_packages_and_membership(self):
        bundle = self._bundle()
        self._membership()
        response = self.client.get(
            reverse("webui:daybook_client_holdings"),
            {"client_id": self.person.pk},
        )
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["packages"]), 1)
        self.assertEqual(data["packages"][0]["id"], bundle.pk)
        self.assertEqual(data["packages"][0]["sessions_remaining"], 5)
        self.assertEqual(len(data["memberships"]), 1)
        self.assertEqual(data["memberships"][0]["discount_percent"], "20.00")

    def test_lookup_unknown_client_is_a_clean_miss(self):
        response = self.client.get(
            reverse("webui:daybook_client_holdings"),
            {"client_id": 99999},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(response.json()["ok"])
