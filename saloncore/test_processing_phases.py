"""PT-1: service processing phases (apply / process / finish).

Pins the phase fields on Service, the per-level overrides on
ServicePrice (nullable = inherit), negative-value validation, and
the salon_data export/import round-trip for both.
"""
import io
import json
import tempfile
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase

from saloncore.models import (
    Salon,
    Service,
    ServiceCategory,
    ServicePrice,
    StaffLevel,
)


def _service(**kwargs):
    salon = Salon.objects.create(name="Phase Salon")
    category = ServiceCategory.objects.create(salon=salon, name="Color")
    defaults = {"name": "Balayage", "category": category,
                "service_minutes": 20, "processing_minutes": 45,
                "finishing_minutes": 15}
    defaults.update(kwargs)
    return Service.objects.create(**defaults)


class ServicePhaseTests(TestCase):
    def test_phase_defaults_are_zero_and_total_unchanged(self):
        service = _service()
        self.assertEqual(service.apply_minutes, 0)
        self.assertEqual(service.phases,
                         (("apply", 0), ("process", 45), ("finish", 15)))
        # apply defaults to 0, so pre-PT-1 totals are unchanged.
        self.assertEqual(service.total_minutes, 20 + 45 + 15)

    def test_phases_sum_toward_total(self):
        service = _service(apply_minutes=30)
        self.assertEqual(service.phases,
                         (("apply", 30), ("process", 45), ("finish", 15)))
        self.assertEqual(service.total_minutes, 30 + 20 + 45 + 15)

    def test_negative_phase_rejected(self):
        service = _service()
        service.apply_minutes = -5
        with self.assertRaises(ValidationError):
            service.full_clean()


class ServicePricePhaseOverrideTests(TestCase):
    def setUp(self):
        self.service = _service(apply_minutes=30)
        level = StaffLevel.objects.create(
            salon=self.service.category.salon, name="Senior")
        self.level = level

    def test_null_overrides_inherit_from_service(self):
        price = ServicePrice.objects.create(
            service=self.service, staff_level=self.level,
            amount=Decimal("120.00"))
        self.assertIsNone(price.apply_minutes)
        self.assertEqual(price.effective_apply_minutes, 30)
        self.assertEqual(price.effective_processing_minutes, 45)
        self.assertEqual(price.effective_finishing_minutes, 15)
        self.assertEqual(price.effective_total_minutes,
                         self.service.total_minutes)

    def test_overrides_win_and_zero_is_an_override(self):
        price = ServicePrice.objects.create(
            service=self.service, staff_level=self.level,
            amount=Decimal("120.00"), apply_minutes=20,
            processing_minutes=40, finishing_minutes=0)
        self.assertEqual(price.effective_phases,
                         (("apply", 20), ("process", 40), ("finish", 0)))
        self.assertEqual(price.effective_total_minutes, 20 + 20 + 40 + 0)

    def test_negative_override_rejected(self):
        price = ServicePrice(
            service=self.service, staff_level=self.level,
            amount=Decimal("120.00"), processing_minutes=-1)
        with self.assertRaises(ValidationError):
            price.full_clean()


class SalonDataPhaseRoundTripTests(TestCase):
    def test_export_import_round_trip(self):
        service = _service(apply_minutes=30)
        level = StaffLevel.objects.create(
            salon=service.category.salon, name="Senior")
        ServicePrice.objects.create(
            service=service, staff_level=level, amount=Decimal("120.00"),
            apply_minutes=20, finishing_minutes=0)

        with tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", delete=False) as fh:
            path = fh.name
        call_command("export_salon_data", path, stdout=io.StringIO())
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        svc_row = data["services"][0]
        self.assertEqual(svc_row["apply_minutes"], 30)
        price_row = data["service_prices"][0]
        self.assertEqual(price_row["apply_minutes"], 20)
        self.assertIsNone(price_row["processing_minutes"])
        self.assertEqual(price_row["finishing_minutes"], 0)

        ServicePrice.objects.all().delete()
        Service.objects.all().delete()
        StaffLevel.objects.all().delete()
        ServiceCategory.objects.all().delete()
        Salon.objects.all().delete()

        call_command("import_salon_data", path, stdout=io.StringIO())
        restored = Service.objects.get()
        self.assertEqual(restored.apply_minutes, 30)
        self.assertEqual(restored.processing_minutes, 45)
        price = ServicePrice.objects.get()
        self.assertEqual(price.apply_minutes, 20)
        self.assertIsNone(price.processing_minutes)
        self.assertEqual(price.finishing_minutes, 0)
        self.assertEqual(price.effective_processing_minutes, 45)
