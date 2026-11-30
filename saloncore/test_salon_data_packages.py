"""Packages & memberships in the salon_data bundle (PK-1).

The standing law: a section the exporter emits must round-trip
through the importer — definitions AND client-held bundles,
with sessions remaining (a computed ledger figure) surviving
the trip because the redemption rows themselves restore.
Synthetic records only.
"""
import io
import json
import tempfile
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from checkout.models import (
    ClientMembership,
    ClientPackage,
    MembershipTemplate,
    Package,
    PackageRedemption,
)
from checkout.packages import sell_membership, sell_package
from checkout.payments import CashProvider
from checkout.sales import complete_sale, create_sale
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory


class SalonDataPackagesRoundTripTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(
            name="Bundle Salon", timezone="America/New_York",
            currency="USD")
        self.category = ServiceCategory.objects.create(
            salon=self.salon, name="Hair", sort_order=1)
        self.cut = Service.objects.create(
            category=self.category, name="Haircut", external_id="svc-cut",
            service_minutes=60)
        self.color = Service.objects.create(
            category=self.category, name="Color", external_id="svc-color",
            service_minutes=90)
        self.client = Client.objects.create(
            salon=self.salon, first_name="Kari", last_name="Zahorik",
            external_id="cli-1")
        self.package = Package.objects.create(
            salon=self.salon, name="Cut Five", service=self.cut,
            sessions=5, price=Decimal("340.00"))
        sale = create_sale(self.salon, client=self.client)
        self.bundle = sell_package(sale, self.package, self.client)
        complete_sale(sale, CashProvider())
        visit = create_sale(self.salon, client=self.client)
        from checkout.packages import apply_package_session
        apply_package_session(visit, self.bundle, Decimal("85.00"))
        self.template = MembershipTemplate.objects.create(
            salon=self.salon, name="Color Club", price=Decimal("99.00"),
            duration_days=90, discount_percent=Decimal("15"))
        self.template.services.set([self.color])
        sale2 = create_sale(self.salon, client=self.client)
        self.membership = sell_membership(
            sale2, self.template, self.client)
        complete_sale(sale2, CashProvider())

    def _export(self):
        fh = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        fh.close()
        call_command(
            "export_salon_data", fh.name, stdout=io.StringIO())
        with open(fh.name, encoding="utf-8") as exported:
            return json.load(exported)

    def _wipe(self):
        PackageRedemption.objects.all().delete()
        ClientPackage.objects.all().delete()
        ClientMembership.objects.all().delete()
        MembershipTemplate.objects.all().delete()
        Package.objects.all().delete()

    def test_sections_round_trip(self):
        before = self._export()
        self.assertEqual(before["counts"]["packages"], 1)
        self.assertEqual(before["counts"]["client_packages"], 1)
        self.assertEqual(before["counts"]["package_redemptions"], 1)
        self.assertEqual(before["counts"]["membership_templates"], 1)
        self.assertEqual(before["counts"]["client_memberships"], 1)

        self._wipe()
        self.assertEqual(ClientPackage.objects.count(), 0)

        fh = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(before, fh)
        fh.close()
        out = io.StringIO()
        call_command("import_salon_data", fh.name, stdout=out)
        self.assertIn("IMPORT_DROPPED unknown_sections=none "
                      "unknown_keys=none", out.getvalue())

        package = Package.objects.get()
        self.assertEqual(package.name, "Cut Five")
        self.assertEqual(package.service.name, "Haircut")
        self.assertEqual(package.sessions, 5)
        self.assertEqual(package.price, Decimal("340.00"))

        bundle = ClientPackage.objects.get()
        self.assertEqual(bundle.client.external_id, "cli-1")
        self.assertEqual(bundle.sessions_total, 5)
        # The redemption restored, so the computed remainder did too.
        self.assertEqual(bundle.sessions_remaining(), 4)
        self.assertEqual(bundle.status, ClientPackage.Status.ACTIVE)
        self.assertEqual(PackageRedemption.objects.count(), 1)

        template = MembershipTemplate.objects.get()
        self.assertEqual(template.discount_percent, Decimal("15"))
        self.assertEqual(
            [s.name for s in template.services.all()], ["Color"])

        membership = ClientMembership.objects.get()
        self.assertEqual(membership.template, template)
        self.assertEqual(
            membership.ends_at - membership.starts_at,
            self.membership.ends_at - self.membership.starts_at,
        )

        after = self._export()
        for section in (
            "packages", "client_packages", "package_redemptions",
            "membership_templates", "client_memberships",
        ):
            self.assertEqual(
                len(after[section]), len(before[section]), section)

    def test_reimport_is_idempotent(self):
        before = self._export()
        fh = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(before, fh)
        fh.close()
        call_command(
            "import_salon_data", fh.name, stdout=io.StringIO())
        self.assertEqual(Package.objects.count(), 1)
        self.assertEqual(ClientPackage.objects.count(), 1)
        self.assertEqual(PackageRedemption.objects.count(), 1)
        self.assertEqual(MembershipTemplate.objects.count(), 1)
        self.assertEqual(ClientMembership.objects.count(), 1)
        bundle = ClientPackage.objects.get()
        self.assertEqual(bundle.sessions_remaining(), 4)
        self.assertIsNotNone(timezone.now())
