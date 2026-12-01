"""ML-1: Location model, scoping helpers, salon_data round-trip."""
import io, json, tempfile
from django.core.management import call_command
from django.db import IntegrityError
from django.test import TestCase
from saloncore.locations import active_locations, default_location, locations_for_salon
from saloncore.models import Location, Resource, Salon


class LocationTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="ML Salon")
        self.other = Salon.objects.create(name="Other Salon")
        self.main = Location.objects.create(
            salon=self.salon, name="Main", address_line1="1 Main St",
            city="Winter Park", phone="555-0100",
            timezone="America/New_York")
        self.closed = Location.objects.create(
            salon=self.salon, name="Annex", is_active=False)
        self.foreign = Location.objects.create(salon=self.other, name="Main")

    def test_crud_and_str(self):
        self.assertEqual(str(self.main), "Main")
        self.main.phone = "555-0111"; self.main.save()
        self.assertEqual(Location.objects.get(pk=self.main.pk).phone, "555-0111")
        self.assertIsNotNone(self.main.created_at)

    def test_unique_name_per_salon_only(self):
        with self.assertRaises(IntegrityError):
            Location.objects.create(salon=self.salon, name="Main")

    def test_helpers(self):
        self.assertEqual(list(locations_for_salon(self.salon)),
                         [self.closed, self.main])  # ordered by name
        self.assertEqual(set(active_locations(self.salon)), {self.main})
        self.assertEqual(default_location(self.salon), self.main)
        empty = Salon.objects.create(name="Empty")
        self.assertIsNone(default_location(empty))

    def test_resource_location_nullable_and_set_null(self):
        r = Resource.objects.create(salon=self.salon, name="Chair 9")
        self.assertIsNone(r.location)
        r.location = self.main; r.save()
        self.main.delete()
        r.refresh_from_db(); self.assertIsNone(r.location)

    def test_salon_data_round_trip(self):
        Resource.objects.create(salon=self.salon, name="Chair 1", location=self.main)
        fh = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
        fh.close()
        call_command("export_salon_data", fh.name, stdout=io.StringIO())
        with open(fh.name, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["counts"]["locations"], 3)
        Resource.objects.all().delete(); Location.objects.all().delete()
        call_command("import_salon_data", fh.name, stdout=io.StringIO())
        restored = Location.objects.get(salon=self.salon, name="Main")
        self.assertEqual(restored.city, "Winter Park")
        self.assertEqual(Resource.objects.get(name="Chair 1").location, restored)
