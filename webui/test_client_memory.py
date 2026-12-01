"""CM-1 Client Memory card: formula, retail and notes in one view."""
import datetime
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from catalog.models import Product
from checkout.models import Sale, SaleItem
from clients.models import Client, ClientNote
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember
from webui.client_memory import build_client_memory


class ClientMemoryTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mem", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Dana")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Colour")
        self.colour = Service.objects.create(
            category=cat, name="Full Colour", service_minutes=90)
        self.cut = Service.objects.create(
            category=cat, name="Cut", service_minutes=60)
        self.amy = Client.objects.create(
            salon=self.salon, first_name="Amy", last_name="A")
        self.bob = Client.objects.create(
            salon=self.salon, first_name="Bob", last_name="B")
        now = timezone.now()
        Appointment.objects.create(
            client=self.amy, staff_member=self.staff, service=self.colour,
            start=now - datetime.timedelta(days=7),
            end=now, status="completed")
        Appointment.objects.create(
            client=self.bob, staff_member=self.staff, service=self.cut,
            start=now - datetime.timedelta(days=1),
            end=now, status="completed")
        self.product = Product.objects.create(
            salon=self.salon, name="Shampoo", price=Decimal("20.00"))
        sale = Sale.objects.create(
            salon=self.salon, client=self.amy,
            status=Sale.Status.COMPLETED, completed_at=now)
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.PRODUCT, product=self.product,
            description="Shampoo", quantity=2, unit_price=Decimal("20.00"))
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.SERVICE, description="Cut",
            quantity=1, unit_price=Decimal("50.00"))
        other = Sale.objects.create(
            salon=self.salon, client=self.bob,
            status=Sale.Status.COMPLETED, completed_at=now)
        SaleItem.objects.create(
            sale=other, kind=SaleItem.Kind.PRODUCT, product=self.product,
            description="Shampoo", quantity=5, unit_price=Decimal("20.00"))
        open_sale = Sale.objects.create(
            salon=self.salon, client=self.amy, status=Sale.Status.OPEN)
        SaleItem.objects.create(
            sale=open_sale, kind=SaleItem.Kind.PRODUCT,
            product=self.product, description="Shampoo", quantity=9,
            unit_price=Decimal("20.00"))
        ClientNote.objects.create(client=self.amy, body="Prefers violet toner")

    def url(self, client):
        return reverse("webui:client_memory", args=[client.pk])

    def test_formula_history_only_that_client(self):
        mem = build_client_memory(self.amy)
        self.assertEqual(
            [e["service_name"] for e in mem["formula_history"]],
            ["Full Colour"])
        html = self.client.get(self.url(self.amy)).content.decode()
        self.assertIn("Full Colour", html)
        self.assertIn("Formula history", html)

    def test_retail_history_counts_and_total(self):
        mem = build_client_memory(self.amy)
        self.assertEqual(mem["retail_count"], 1)
        self.assertEqual(mem["retail_units"], 2)
        self.assertEqual(mem["retail_total"], Decimal("40.00"))
        html = self.client.get(self.url(self.amy)).content.decode()
        self.assertIn("Shampoo", html)
        self.assertIn("40.00", html)

    def test_notes_shown(self):
        html = self.client.get(self.url(self.amy)).content.decode()
        self.assertIn("Prefers violet toner", html)

    def test_empty_client_renders_cleanly(self):
        empty = Client.objects.create(
            salon=self.salon, first_name="Eve", last_name="E")
        resp = self.client.get(self.url(empty))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn("No service history yet", html)
        self.assertIn("No retail purchases yet", html)
        self.assertIn("No record notes yet", html)

    def test_missing_client_404(self):
        resp = self.client.get(reverse("webui:client_memory", args=[999999]))
        self.assertEqual(resp.status_code, 404)
