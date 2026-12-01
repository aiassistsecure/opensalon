"""RES-1: bookable resources + service-resource requirements.

Model validation, the ``Service.required_resources`` helper, admin
registration, and the salon_data export/import round-trip for the
new ``resources`` / ``service_resource_requirements`` sections.
Synthetic records only.
"""
import io
import json
import tempfile

from django.contrib import admin
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase

from saloncore.models import (
    Resource,
    Salon,
    Service,
    ServiceCategory,
    ServiceResourceRequirement,
)


class ResourceFixtures(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint Test")
        self.category = ServiceCategory.objects.create(
            salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=self.category, name="Colour",
            service_minutes=60)
        self.plain = Service.objects.create(
            category=self.category, name="Consult",
            service_minutes=15)
        self.chair = Resource.objects.create(
            salon=self.salon, name="Chair 1", kind="chair")
        self.room = Resource.objects.create(
            salon=self.salon, name="Room A", kind="room", capacity=2)
        self.retired = Resource.objects.create(
            salon=self.salon, name="Old Chair", kind="chair",
            active=False)


class ResourceModelTests(ResourceFixtures):
    def test_defaults(self):
        self.assertEqual(self.chair.kind, "chair")
        self.assertEqual(self.chair.capacity, 1)
        self.assertTrue(self.chair.active)
        self.assertEqual(str(self.chair), "Chair 1")

    def test_kind_choices(self):
        self.assertEqual(
            {value for value, _label in Resource.Kind.choices},
            {"chair", "room", "equipment"})

    def test_capacity_must_be_at_least_one(self):
        bad = Resource(salon=self.salon, name="Zero", capacity=0)
        with self.assertRaises(ValidationError):
            bad.full_clean()

    def test_duplicate_name_per_salon_rejected(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Resource.objects.create(
                    salon=self.salon, name="Chair 1")


class RequirementValidationTests(ResourceFixtures):
    def test_quantity_zero_fails_validation(self):
        req = ServiceResourceRequirement(
            service=self.service, resource=self.chair, quantity=0)
        with self.assertRaises(ValidationError):
            req.full_clean()

    def test_quantity_zero_fails_at_database(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ServiceResourceRequirement.objects.create(
                    service=self.service, resource=self.chair,
                    quantity=0)

    def test_quantity_defaults_to_one(self):
        req = ServiceResourceRequirement.objects.create(
            service=self.service, resource=self.chair)
        self.assertEqual(req.quantity, 1)

    def test_duplicate_service_resource_pair_rejected(self):
        ServiceResourceRequirement.objects.create(
            service=self.service, resource=self.chair)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ServiceResourceRequirement.objects.create(
                    service=self.service, resource=self.chair,
                    quantity=2)


class RequiredResourcesHelperTests(ResourceFixtures):
    def test_lists_requirements_with_quantities(self):
        ServiceResourceRequirement.objects.create(
            service=self.service, resource=self.room, quantity=1)
        ServiceResourceRequirement.objects.create(
            service=self.service, resource=self.chair, quantity=2)
        rows = list(self.service.required_resources())
        self.assertEqual(
            [(r.resource.name, r.quantity) for r in rows],
            [("Chair 1", 2), ("Room A", 1)])

    def test_excludes_inactive_resources(self):
        ServiceResourceRequirement.objects.create(
            service=self.service, resource=self.chair)
        ServiceResourceRequirement.objects.create(
            service=self.service, resource=self.retired)
        rows = list(self.service.required_resources())
        self.assertEqual([r.resource.name for r in rows], ["Chair 1"])

    def test_service_with_no_requirements_needs_none(self):
        self.assertEqual(list(self.plain.required_resources()), [])


class ResourceAdminTests(ResourceFixtures):
    def test_models_registered_in_admin(self):
        self.assertIn(Resource, admin.site._registry)
        self.assertIn(ServiceResourceRequirement, admin.site._registry)


class SalonDataResourceRoundTripTests(ResourceFixtures):
    def _export(self):
        fh = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        fh.close()
        out = io.StringIO()
        call_command(
            "export_salon_data", fh.name, stdout=out)
        with open(fh.name, encoding="utf-8") as exported:
            return fh.name, json.load(exported)

    def test_export_import_round_trip(self):
        ServiceResourceRequirement.objects.create(
            service=self.service, resource=self.chair, quantity=2)
        ServiceResourceRequirement.objects.create(
            service=self.service, resource=self.retired, quantity=1)
        path, data = self._export()
        self.assertEqual(data["counts"]["resources"], 3)
        self.assertEqual(
            data["counts"]["service_resource_requirements"], 2)
        by_name = {r["name"]: r for r in data["resources"]}
        self.assertEqual(by_name["Room A"]["kind"], "room")
        self.assertEqual(by_name["Room A"]["capacity"], 2)
        self.assertFalse(by_name["Old Chair"]["active"])

        ServiceResourceRequirement.objects.all().delete()
        Resource.objects.all().delete()
        out = io.StringIO()
        call_command("import_salon_data", path, stdout=out)
        self.assertIn("IMPORT_SUMMARY", out.getvalue())

        restored = {
            r.name: r for r in Resource.objects.filter(salon=self.salon)}
        self.assertEqual(set(restored), {"Chair 1", "Room A", "Old Chair"})
        self.assertEqual(restored["Room A"].capacity, 2)
        self.assertFalse(restored["Old Chair"].active)
        rows = list(self.service.required_resources())
        self.assertEqual(
            [(r.resource.name, r.quantity) for r in rows],
            [("Chair 1", 2)])
        self.assertEqual(
            ServiceResourceRequirement.objects.filter(
                service=self.service).count(), 2)

    def test_old_file_without_sections_imports(self):
        path, data = self._export()
        del data["resources"]
        del data["service_resource_requirements"]
        del data["counts"]["resources"]
        del data["counts"]["service_resource_requirements"]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        out = io.StringIO()
        call_command("import_salon_data", path, stdout=out)
        self.assertIn("IMPORT_SUMMARY", out.getvalue())
