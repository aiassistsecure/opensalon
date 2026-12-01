"""Payroll page + exports (2026-12-01): the goal-gated pay run
in the UI, with CSV and PDF downloads of the same engine rows.

Seeding mirrors bookings.test_payroll_report: a stylist who
works five tracked days and settles $1,200 of services meets
the $1,200 period goal ($300 x min(5, 4)) and is paid 43%
commission = $516.00.
"""
import datetime
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from bookings.models import Appointment
from checkout.models import Sale, SaleItem
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory
from team.models import AttendanceRecord, StaffMember

MON = datetime.date(2026, 11, 2)  # Monday
SUN = datetime.date(2026, 11, 8)
UTC = datetime.timezone.utc
RANGE = {"preset": "custom", "start": "2026-11-02", "end": "2026-11-08"}


def at(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=UTC)


class PayrollPageTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint", timezone="UTC")
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.cut = Service.objects.create(
            category=category, name="Haircut", service_minutes=45)
        self.guest = Client.objects.create(
            salon=self.salon, first_name="Guest", last_name="One")
        self.dawn = StaffMember.objects.create(
            salon=self.salon, display_name="Dawn Davalos")
        for offset in range(5):
            day = MON + datetime.timedelta(days=offset)
            AttendanceRecord.objects.create(
                staff_member=self.dawn, event_type="check_in",
                recorded_at=at(day, 9))
            AttendanceRecord.objects.create(
                staff_member=self.dawn, event_type="check_out",
                recorded_at=at(day, 17))
        start = at(MON + datetime.timedelta(days=2), 10)
        Appointment.objects.create(
            client=self.guest, staff_member=self.dawn, service=self.cut,
            start=start, end=start + datetime.timedelta(minutes=45),
            status=Appointment.Status.BOOKED)
        sale = Sale.objects.create(
            salon=self.salon, client=self.guest, status=Sale.Status.COMPLETED)
        stamp = at(MON + datetime.timedelta(days=2), 12)
        Sale.objects.filter(pk=sale.pk).update(
            created_at=stamp, completed_at=stamp)
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.SERVICE, quantity=1,
            unit_price=Decimal("1200.00"), service=self.cut)

    def test_page_shows_the_run(self):
        response = self.client.get(reverse("webui:payroll"), RANGE)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Dawn Davalos")
        self.assertContains(response, "Commission")
        self.assertContains(response, "$516")
        self.assertContains(response, "$1,200")

    def test_page_default_period_loads(self):
        response = self.client.get(reverse("webui:payroll"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Payroll")

    def test_nav_links_to_payroll(self):
        response = self.client.get(reverse("webui:payroll"), RANGE)
        self.assertContains(response, 'href="/payroll/"')

    def test_csv_export_matches_the_engine(self):
        response = self.client.get(reverse("webui:payroll_export_csv"), RANGE)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/csv"))
        body = response.content.decode()
        self.assertIn("staff_name", body)
        self.assertIn("Dawn Davalos", body)
        self.assertIn("516.00", body)
        self.assertIn("commission", body)

    def test_pdf_export_is_a_real_pdf(self):
        response = self.client.get(reverse("webui:payroll_export_pdf"), RANGE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))
        self.assertGreater(len(response.content), 1000)

    def test_review_unmatched_line_before_export(self):
        from django.contrib.auth import get_user_model
        from urllib.parse import urlencode

        AttendanceRecord.objects.all().delete()
        self.dawn.daily_service_goal = Decimal("450")
        self.dawn.save()
        sale = Sale.objects.create(salon=self.salon, status=Sale.Status.COMPLETED)
        Sale.objects.filter(pk=sale.pk).update(completed_at=at(MON, 12))
        item = SaleItem.objects.create(sale=sale, kind="service", description="Imported color",
                                       quantity=1, unit_price=Decimal("105"))
        url = reverse("webui:payroll_assign_credit") + "?" + urlencode(RANGE)
        assignment = {"line": item.pk, "stylist": self.dawn.pk}
        self.assertEqual(self.client.post(url, assignment).status_code, 403)
        admin = get_user_model().objects.create_superuser("deskadmin", password="testing")
        self.client.force_login(admin)
        page = self.client.get(reverse("webui:payroll"), RANGE)
        for label in ("Imported color", "$105", "$450", "Pending time", "Assign credit"):
            self.assertContains(page, label)
        for fmt in ("csv", "pdf"):
            self.assertEqual(self.client.get(reverse("webui:payroll_export_" + fmt), RANGE).status_code, 409)
        self.assertEqual(self.client.post(url, assignment).status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.performed_by_id, self.dawn.pk)
        self.assertEqual(self.client.post(url, assignment).status_code, 409)
        page = self.client.get(reverse("webui:payroll"), RANGE)
        self.assertContains(page, "$1,305")
        self.assertNotContains(page, "Assign credit")
        self.assertEqual(self.client.get(reverse("webui:payroll_export_csv"), RANGE).status_code, 200)
