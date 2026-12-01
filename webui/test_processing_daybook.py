"""Day book processing overlap (PT-3).

A service with a process phase renders its block with the process
segment visually distinct (its own hatched sub-segment, computed
in the view from the service's effective phases), and a second
guest booked inside that window renders legibly beside it. A
service with processing_minutes = 0 renders exactly as before.
"""
import datetime
from decimal import Decimal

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
from team.models import RosterPattern, StaffMember


class ProcessingDayBookTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.salon = Salon.objects.create(name="Mint On The Avenue")
        self.level = StaffLevel.objects.create(
            name="Level 6", salon=self.salon
        )
        category = ServiceCategory.objects.create(
            name="Color", salon=self.salon
        )
        # 15 apply + 15 hands-on + 30 processing + 15 finishing = 75.
        self.color = Service.objects.create(
            name="Full Color", category=category, service_minutes=15,
            apply_minutes=15, processing_minutes=30, finishing_minutes=15,
        )
        ServicePrice.objects.create(
            service=self.color, staff_level=self.level,
            amount=Decimal("120.00"),
        )
        self.cut = Service.objects.create(
            name="Women's Haircut", category=category, service_minutes=45,
        )
        ServicePrice.objects.create(
            service=self.cut, staff_level=self.level,
            amount=Decimal("85.00"),
        )
        self.member = StaffMember.objects.create(
            display_name="Maribel Gonzalez", salon=self.salon,
            staff_level=self.level,
        )
        RosterPattern.objects.create(
            staff_member=self.member,
            weekday=RosterPattern.Weekday.MONDAY,
            start_time=datetime.time(9, 0),
            end_time=datetime.time(17, 0),
        )
        self.guest_a = SalonClient.objects.create(
            salon=self.salon, first_name="Ana", last_name="Reyes",
            phone="407-555-0101",
        )
        self.guest_b = SalonClient.objects.create(
            salon=self.salon, first_name="Beth", last_name="Kwan",
            phone="407-555-0102",
        )

    def _appt(self, person, service, sh, sm, eh, em):
        return Appointment.objects.create(
            client=person, staff_member=self.member, service=service,
            start=timezone.make_aware(datetime.datetime(2026, 11, 2, sh, sm)),
            end=timezone.make_aware(datetime.datetime(2026, 11, 2, eh, em)),
            status="booked",
        )

    def _get(self):
        return self.client.get(
            reverse("webui:daybook"), {"date": "2026-11-02"}
        )

    def _blocks(self, response):
        return response.context["staff_columns"][0]["blocks"]

    def test_processing_block_carries_segment_data(self):
        self._appt(self.guest_a, self.color, 10, 0, 11, 15)
        response = self._get()
        block = self._blocks(response)[0]
        self.assertTrue(block["has_processing"])
        self.assertEqual(
            block["process_label"],
            "Processing 10:30 AM – 11 AM · stylist free",
        )
        process = [s for s in block["segments"] if s["is_process"]]
        self.assertEqual(len(process), 1)
        # Process starts after apply+hands-on (30 of 75 min) and
        # lasts 30 of 75 min.
        self.assertEqual(process[0]["top"], 40.0)
        self.assertEqual(process[0]["height"], 40.0)
        self.assertEqual(
            [s["name"] for s in block["segments"]],
            ["apply", "hands-on", "process", "finish"],
        )

    def test_processing_block_renders_distinct_markup(self):
        self._appt(self.guest_a, self.color, 10, 0, 11, 15)
        html = self._get().content.decode()
        self.assertIn("has-processing", html)
        self.assertIn(
            '<div class="b-process" style="top:40.0%;height:40.0%"',
            html,
        )
        self.assertIn('<span class="b-process-tag">Processing</span>', html)
        self.assertIn("Processing 10:30 AM – 11 AM · stylist free", html)

    def test_second_guest_inside_process_window_renders_legibly(self):
        # Guest B's cut sits entirely inside guest A's process
        # window (10:30–11:00): both blocks render, in separate
        # overlap lanes, neither hidden.
        self._appt(self.guest_a, self.color, 10, 0, 11, 15)
        self._appt(self.guest_b, self.cut, 10, 30, 11, 15)
        response = self._get()
        html = response.content.decode()
        self.assertIn("Ana Reyes", html)
        self.assertIn("Beth Kwan", html)
        blocks = self._blocks(response)
        self.assertEqual(len(blocks), 2)
        self.assertEqual({b["lane"] for b in blocks}, {0, 1})
        self.assertTrue(all(b["width"] == 50.0 for b in blocks))

    def test_zero_processing_renders_exactly_as_before(self):
        self._appt(self.guest_b, self.cut, 10, 0, 10, 45)
        response = self._get()
        block = self._blocks(response)[0]
        self.assertFalse(block["has_processing"])
        self.assertEqual(block["segments"], [])
        self.assertEqual(block["process_label"], "")
        html = response.content.decode()
        self.assertNotIn("b-process", html)
        self.assertNotIn("has-processing", html)
