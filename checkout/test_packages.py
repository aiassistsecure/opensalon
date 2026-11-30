"""Packages & memberships: the backend law (PK-1).

Selling mirrors gift cards (a line on a normal sale, settled
through the usual tenders; the held bundle is the record).
Spending a session mirrors deposits (the redemption row is the
ledger; sessions remaining is computed, never stored;
exactly-once per sale). A membership discount is a plain
recorded line discount computed from the live template percent
— window edges and coverage are the model's own math.
"""
from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone

from checkout.models import (
    ClientMembership,
    ClientPackage,
    MembershipTemplate,
    Package,
    PackageRedemption,
    Payment,
    Sale,
    SaleItem,
)
from checkout.packages import (
    active_memberships,
    apply_package_session,
    membership_discount,
    package_amount_for_sale,
    sell_membership,
    sell_package,
    spendable_packages,
)
from checkout.payments import CashProvider
from checkout.sales import complete_sale, create_sale
from checkout.summary import daily_sales_summary
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory


class PackagesBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint On The Avenue")
        self.category = ServiceCategory.objects.create(
            name="Hair", salon=self.salon
        )
        self.cut = Service.objects.create(
            name="Women's Haircut", category=self.category,
            service_minutes=60,
        )
        self.color = Service.objects.create(
            name="Single Process", category=self.category,
            service_minutes=90,
        )
        self.client = Client.objects.create(
            salon=self.salon, first_name="Kari", last_name="Zahorik"
        )
        self.other_client = Client.objects.create(
            salon=self.salon, first_name="Sam", last_name="Other"
        )
        self.package = Package.objects.create(
            salon=self.salon, name="Cut Five", service=self.cut,
            sessions=5, price=Decimal("340.00"),
        )

    def _buy_package(self, client=None, package=None):
        sale = create_sale(self.salon, client=client or self.client)
        bundle = sell_package(sale, package or self.package,
                              client or self.client)
        complete_sale(sale, CashProvider())
        return bundle

    def _buy_membership(self, template, client=None):
        sale = create_sale(self.salon, client=client or self.client)
        membership = sell_membership(sale, template, client or self.client)
        complete_sale(sale, CashProvider())
        return membership

    def _visit_sale(self, amount="85.00", client=None):
        sale = create_sale(self.salon, client=client or self.client)
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.SERVICE, service=self.cut,
            description="Women's Haircut", unit_price=Decimal(amount),
        )
        return sale


class PackageSellTests(PackagesBase):
    def test_sell_creates_bundle_line_and_computed_sessions(self):
        bundle = self._buy_package()
        self.assertEqual(bundle.status, ClientPackage.Status.ACTIVE)
        self.assertEqual(bundle.sessions_total, 5)
        self.assertEqual(bundle.sessions_used(), 0)
        self.assertEqual(bundle.sessions_remaining(), 5)
        line = bundle.sale.items.get()
        self.assertEqual(line.kind, SaleItem.Kind.PACKAGE)
        self.assertEqual(line.unit_price, Decimal("340.00"))
        self.assertEqual(bundle.sale.status, Sale.Status.COMPLETED)

    def test_sell_refuses_inactive_foreign_and_closed_sale(self):
        sale = create_sale(self.salon, client=self.client)
        inactive = Package.objects.create(
            salon=self.salon, name="Old", service=self.cut, sessions=2,
            price=Decimal("10.00"), active=False,
        )
        with self.assertRaises(ValueError):
            sell_package(sale, inactive, self.client)
        other = Salon.objects.create(name="Other Salon")
        foreign = Package.objects.create(
            salon=other, name="Foreign", service=self.cut, sessions=2,
            price=Decimal("10.00"),
        )
        with self.assertRaises(ValueError):
            sell_package(sale, foreign, self.client)
        bundle_sale = self._buy_package().sale
        with self.assertRaises(ValueError):
            sell_package(bundle_sale, self.package, self.client)

    def test_package_sale_line_sits_outside_gross_split(self):
        bundle = self._buy_package()
        visit = self._visit_sale()
        complete_sale(visit, CashProvider())
        day = bundle.sale.completed_at.astimezone(
            ZoneInfo(self.salon.timezone)
        ).date()
        summary = daily_sales_summary(self.salon, day)
        # The service visit counts; the $340 package line does not.
        self.assertEqual(summary.service_total, Decimal("85.00"))
        self.assertEqual(summary.retail_total, Decimal("0.00"))
        self.assertEqual(summary.series_total, Decimal("0.00"))
        self.assertEqual(summary.gross_total, Decimal("85.00"))


class PackageRedeemTests(PackagesBase):
    def test_redeem_spends_one_session_and_records_package_tender(self):
        bundle = self._buy_package()
        sale = self._visit_sale()
        redemption = apply_package_session(
            sale, bundle, Decimal("85.00")
        )
        self.assertEqual(redemption.sale, sale)
        self.assertEqual(bundle.sessions_remaining(), 4)
        bundle.refresh_from_db()
        self.assertEqual(bundle.status, ClientPackage.Status.ACTIVE)
        payment = sale.payments.get()
        self.assertEqual(payment.method, Payment.Method.PACKAGE)
        self.assertEqual(payment.amount, Decimal("85.00"))
        self.assertEqual(redemption.payment, payment)
        self.assertEqual(
            package_amount_for_sale(sale), Decimal("85.00")
        )

    def test_last_session_exhausts_and_further_spend_refuses(self):
        one = Package.objects.create(
            salon=self.salon, name="Cut One", service=self.cut,
            sessions=1, price=Decimal("85.00"),
        )
        bundle = self._buy_package(package=one)
        apply_package_session(self._visit_sale(), bundle, Decimal("85.00"))
        bundle.refresh_from_db()
        self.assertEqual(bundle.status, ClientPackage.Status.EXHAUSTED)
        self.assertEqual(bundle.sessions_remaining(), 0)
        self.assertEqual(spendable_packages(self.client), [])
        with self.assertRaises(ValueError):
            apply_package_session(
                self._visit_sale(), bundle, Decimal("85.00")
            )
        self.assertEqual(PackageRedemption.objects.count(), 1)

    def test_same_sale_cannot_be_settled_twice(self):
        bundle = self._buy_package()
        sale = self._visit_sale()
        apply_package_session(sale, bundle, Decimal("85.00"))
        with self.assertRaises(ValueError):
            apply_package_session(sale, bundle, Decimal("85.00"))
        self.assertEqual(PackageRedemption.objects.count(), 1)
        self.assertEqual(bundle.sessions_remaining(), 4)

    def test_other_clients_bundle_refuses(self):
        bundle = self._buy_package()
        sale = self._visit_sale(client=self.other_client)
        with self.assertRaises(ValueError):
            apply_package_session(sale, bundle, Decimal("85.00"))
        self.assertEqual(PackageRedemption.objects.count(), 0)

    def test_cancelled_bundle_refuses(self):
        bundle = self._buy_package()
        bundle.status = ClientPackage.Status.CANCELLED
        bundle.save(update_fields=["status"])
        with self.assertRaises(ValueError):
            apply_package_session(
                self._visit_sale(), bundle, Decimal("85.00")
            )


class MembershipTests(PackagesBase):
    def _template(self, percent="20", days=30, services=()):
        template = MembershipTemplate.objects.create(
            salon=self.salon, name="Member", price=Decimal("99.00"),
            duration_days=days, discount_percent=Decimal(percent),
        )
        if services:
            template.services.set(services)
        return template

    def test_sell_snapshots_the_window(self):
        membership = self._buy_membership(self._template(days=30))
        self.assertEqual(
            membership.ends_at - membership.starts_at,
            timedelta(days=30),
        )
        line = membership.sale.items.get()
        self.assertEqual(line.kind, SaleItem.Kind.MEMBERSHIP)
        self.assertTrue(membership.is_active())
        self.assertEqual(membership.status(), "active")

    def test_window_edges(self):
        membership = self._buy_membership(self._template())
        self.assertFalse(
            membership.is_active(membership.starts_at - timedelta(seconds=1))
        )
        self.assertTrue(membership.is_active(membership.starts_at))
        self.assertTrue(
            membership.is_active(membership.ends_at - timedelta(seconds=1))
        )
        self.assertFalse(membership.is_active(membership.ends_at))
        self.assertEqual(
            membership.status(membership.ends_at), "expired"
        )
        self.assertEqual(
            membership.status(membership.starts_at - timedelta(days=1)),
            "scheduled",
        )
        membership.cancelled = True
        membership.save(update_fields=["cancelled"])
        self.assertFalse(membership.is_active())
        self.assertEqual(membership.status(), "cancelled")
        self.assertEqual(active_memberships(self.client), [])

    def test_discount_math_all_services(self):
        self._buy_membership(self._template(percent="20"))
        membership, discount = membership_discount(
            self.client, self.cut, Decimal("85.00")
        )
        self.assertIsNotNone(membership)
        self.assertEqual(discount, Decimal("17.00"))
        # The best percent wins when two memberships are live.
        self._buy_membership(self._template(percent="10"))
        _, discount = membership_discount(
            self.client, self.color, Decimal("100.00")
        )
        self.assertEqual(discount, Decimal("20.00"))

    def test_discount_rounds_half_up_and_caps_at_the_line(self):
        self._buy_membership(self._template(percent="15"))
        _, discount = membership_discount(
            self.client, self.cut, Decimal("10.05")
        )
        self.assertEqual(discount, Decimal("1.51"))
        self._buy_membership(self._template(percent="100"))
        _, discount = membership_discount(
            self.client, self.cut, Decimal("42.00")
        )
        self.assertEqual(discount, Decimal("42.00"))

    def test_chosen_set_limits_coverage(self):
        self._buy_membership(self._template(services=[self.cut]))
        _, discount = membership_discount(
            self.client, self.cut, Decimal("85.00")
        )
        self.assertEqual(discount, Decimal("17.00"))
        membership, discount = membership_discount(
            self.client, self.color, Decimal("85.00")
        )
        self.assertIsNone(membership)
        self.assertEqual(discount, Decimal("0.00"))

    def test_expired_membership_discounts_nothing(self):
        membership = self._buy_membership(self._template())
        later = membership.ends_at + timedelta(days=1)
        found, discount = membership_discount(
            self.client, self.cut, Decimal("85.00"), at=later
        )
        self.assertIsNone(found)
        self.assertEqual(discount, Decimal("0.00"))
