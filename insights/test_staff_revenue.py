from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from bookings.models import Appointment
from checkout.models import Sale, SaleItem
from clients.models import Client
from insights.staff_revenue import StaffRevenue, revenue_by_staff
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember

UTC = ZoneInfo("UTC")


class RevenueByStaffTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.other = Salon.objects.create(name="Other Salon", timezone="UTC")
        self.staff_a = StaffMember.objects.create(
            salon=self.salon, display_name="Alice"
        )
        self.staff_b = StaffMember.objects.create(
            salon=self.salon, display_name="Bob"
        )
        self.client_a = Client.objects.create(
            salon=self.salon, first_name="Ann", last_name="A"
        )
        self.client_b = Client.objects.create(
            salon=self.salon, first_name="Ben", last_name="B"
        )
        self.client_c = Client.objects.create(
            salon=self.salon, first_name="Cat", last_name="C"
        )
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.cut = Service.objects.create(
            category=category, name="Haircut", service_minutes=45
        )
        self.colour = Service.objects.create(
            category=category, name="Colour", service_minutes=60
        )
        # Fixed week: Monday 2026-11-02 through Sunday 2026-11-08.
        self.start = date(2026, 11, 2)
        self.end = date(2026, 11, 8)

    def _appt(self, client, staff, *, day_offset=0, service=None,
              status=Appointment.Status.BOOKED):
        start = datetime(2026, 11, 2 + day_offset, 10, 0, tzinfo=UTC)
        return Appointment.objects.create(
            client=client, staff_member=staff,
            service=service or self.cut, start=start,
            end=start + timedelta(minutes=45), status=status,
        )

    def _sale(self, client=None, *, day_offset=0,
              status=Sale.Status.COMPLETED, completed=True):
        sale = Sale.objects.create(
            salon=self.salon, client=client, status=status
        )
        stamp = datetime(2026, 11, 2 + day_offset, 12, 0, tzinfo=UTC)
        updates = {"created_at": stamp}
        if completed:
            updates["completed_at"] = stamp
        Sale.objects.filter(pk=sale.pk).update(**updates)
        sale.refresh_from_db()
        return sale

    def _item(self, sale, kind, price, *, quantity=1, service=None):
        return SaleItem.objects.create(
            sale=sale, kind=kind, quantity=quantity,
            unit_price=Decimal(price), service=service,
        )

    def _by_name(self, rows):
        return {row.display_name: row for row in rows}

    def test_two_staff_plus_unattributed_ordered_by_total(self):
        self._appt(self.client_a, self.staff_a, day_offset=1)
        sale_a = self._sale(self.client_a, day_offset=1)
        self._item(sale_a, SaleItem.Kind.SERVICE, "85.00", service=self.cut)
        self._item(sale_a, SaleItem.Kind.PRODUCT, "24.00")
        self._appt(self.client_b, self.staff_b, day_offset=2)
        sale_b = self._sale(self.client_b, day_offset=2)
        self._item(sale_b, SaleItem.Kind.SERVICE, "50.00", service=self.cut)
        sale_c = self._sale(self.client_c, day_offset=3)  # no appointment
        self._item(sale_c, SaleItem.Kind.SERVICE, "30.00", service=self.cut)

        rows = revenue_by_staff(self.salon, self.start, self.end)
        self.assertTrue(all(isinstance(r, StaffRevenue) for r in rows))
        self.assertEqual(
            [r.display_name for r in rows], ["Alice", "Bob", "Unattributed"]
        )
        by_name = self._by_name(rows)
        alice = by_name["Alice"]
        self.assertEqual(alice.staff, self.staff_a)
        self.assertEqual(alice.service_revenue, Decimal("85.00"))
        self.assertEqual(alice.retail_revenue, Decimal("24.00"))
        self.assertEqual(alice.total, Decimal("109.00"))
        self.assertEqual(alice.sale_count, 1)
        self.assertEqual(by_name["Bob"].total, Decimal("50.00"))
        self.assertEqual(by_name["Bob"].sale_count, 1)
        unattributed = by_name["Unattributed"]
        self.assertIsNone(unattributed.staff)
        self.assertEqual(unattributed.total, Decimal("30.00"))
        self.assertEqual(unattributed.sale_count, 1)

    def test_unattributed_row_omitted_when_all_attributed(self):
        self._appt(self.client_a, self.staff_a, day_offset=0)
        sale = self._sale(self.client_a, day_offset=0)
        self._item(sale, SaleItem.Kind.SERVICE, "85.00", service=self.cut)
        rows = revenue_by_staff(self.salon, self.start, self.end)
        self.assertEqual([r.display_name for r in rows], ["Alice"])

    def test_voided_and_open_sales_excluded(self):
        self._appt(self.client_a, self.staff_a, day_offset=0)
        for status in (Sale.Status.VOIDED, Sale.Status.OPEN):
            sale = self._sale(self.client_a, day_offset=0, status=status)
            self._item(sale, SaleItem.Kind.SERVICE, "999.00", service=self.cut)
        sale = self._sale(self.client_c, day_offset=0, status=Sale.Status.VOIDED)
        self._item(sale, SaleItem.Kind.SERVICE, "999.00", service=self.cut)
        self.assertEqual(revenue_by_staff(self.salon, self.start, self.end), [])

    def test_window_boundaries_inclusive(self):
        for client, staff, offset in (
            (self.client_a, self.staff_a, 0),   # start bound
            (self.client_b, self.staff_b, 6),   # end bound
        ):
            self._appt(client, staff, day_offset=offset)
            sale = self._sale(client, day_offset=offset)
            self._item(sale, SaleItem.Kind.SERVICE, "40.00", service=self.cut)
        for offset in (-1, 7):  # outside the window
            self._appt(self.client_c, self.staff_a, day_offset=offset)
            sale = self._sale(self.client_c, day_offset=offset)
            self._item(sale, SaleItem.Kind.SERVICE, "999.00", service=self.cut)
        rows = revenue_by_staff(self.salon, self.start, self.end)
        self.assertEqual(
            {r.display_name: r.total for r in rows},
            {"Alice": Decimal("40.00"), "Bob": Decimal("40.00")},
        )

    def test_empty_and_reversed_windows_return_empty_list(self):
        self.assertEqual(revenue_by_staff(self.salon, self.start, self.end), [])
        self.assertEqual(revenue_by_staff(self.salon, self.end, self.start), [])

    def test_sale_without_completed_at_uses_created_at(self):
        self._appt(self.client_a, self.staff_a, day_offset=1)
        sale = self._sale(self.client_a, day_offset=1, completed=False)
        Sale.objects.filter(pk=sale.pk).update(completed_at=None)
        self._item(sale, SaleItem.Kind.SERVICE, "60.00", service=self.cut)
        rows = revenue_by_staff(self.salon, self.start, self.end)
        self.assertEqual([r.display_name for r in rows], ["Alice"])
        self.assertEqual(rows[0].total, Decimal("60.00"))

    def test_service_mismatch_and_cancelled_appointment_unattributed(self):
        self._appt(self.client_a, self.staff_a, day_offset=0, service=self.colour)
        sale = self._sale(self.client_a, day_offset=0)
        self._item(sale, SaleItem.Kind.SERVICE, "85.00", service=self.cut)
        self._appt(
            self.client_b, self.staff_b, day_offset=0,
            status=Appointment.Status.CANCELLED,
        )
        sale_b = self._sale(self.client_b, day_offset=0)
        self._item(sale_b, SaleItem.Kind.SERVICE, "50.00", service=self.cut)
        rows = revenue_by_staff(self.salon, self.start, self.end)
        self.assertEqual([r.display_name for r in rows], ["Unattributed"])
        self.assertEqual(rows[0].total, Decimal("135.00"))
        self.assertEqual(rows[0].sale_count, 2)

    def test_series_revenue_attributed_and_included_in_total(self):
        self._appt(self.client_a, self.staff_a, day_offset=1)
        sale_a = self._sale(self.client_a, day_offset=1)
        self._item(sale_a, SaleItem.Kind.SERVICE, "85.00", service=self.cut)
        self._item(sale_a, SaleItem.Kind.SERIES, "150.00", quantity=2)
        sale_c = self._sale(self.client_c, day_offset=3)  # no appointment
        self._item(sale_c, SaleItem.Kind.SERIES, "50.00")
        rows = revenue_by_staff(self.salon, self.start, self.end)
        by_name = self._by_name(rows)
        alice = by_name["Alice"]
        self.assertEqual(alice.series_revenue, Decimal("300.00"))
        self.assertEqual(alice.series, Decimal("300.00"))
        self.assertEqual(alice.total, Decimal("385.00"))
        self.assertEqual(
            alice.total,
            alice.service_revenue + alice.retail_revenue
            + alice.series_revenue,
        )
        unattributed = by_name["Unattributed"]
        self.assertEqual(unattributed.series_revenue, Decimal("50.00"))
        self.assertEqual(unattributed.total, Decimal("50.00"))
        self.assertEqual(unattributed.sale_count, 1)

    def test_series_only_sale_attributes_to_single_staff_that_day(self):
        self._appt(self.client_a, self.staff_a, day_offset=0)
        sale = self._sale(self.client_a, day_offset=0)
        self._item(sale, SaleItem.Kind.SERIES, "200.00")
        rows = revenue_by_staff(self.salon, self.start, self.end)
        self.assertEqual([r.display_name for r in rows], ["Alice"])
        self.assertEqual(rows[0].series_revenue, Decimal("200.00"))
        self.assertEqual(rows[0].total, Decimal("200.00"))
        self.assertEqual(rows[0].sale_count, 1)

    def test_retail_only_sale_attributes_to_single_staff_that_day(self):
        self._appt(self.client_a, self.staff_a, day_offset=0)
        sale = self._sale(self.client_a, day_offset=0)
        self._item(sale, SaleItem.Kind.PRODUCT, "24.00", quantity=2)
        rows = revenue_by_staff(self.salon, self.start, self.end)
        self.assertEqual([r.display_name for r in rows], ["Alice"])
        self.assertEqual(rows[0].retail_revenue, Decimal("48.00"))
        self.assertEqual(rows[0].service_revenue, Decimal("0.00"))

    def test_rich_seed_parity(self):
        # Service match: the earliest matching appointment wins, so
        # Bob's appointment (created first) beats Alice's later one.
        self._appt(self.client_a, self.staff_b, day_offset=0)
        self._appt(self.client_a, self.staff_a, day_offset=0)
        service_sale = self._sale(self.client_a, day_offset=0)
        self._item(
            service_sale, SaleItem.Kind.SERVICE, "80.00", service=self.cut
        )
        # Retail-only sale with exactly one candidate staff member.
        self._appt(self.client_b, self.staff_a, day_offset=1)
        retail_sale = self._sale(self.client_b, day_offset=1)
        self._item(retail_sale, SaleItem.Kind.PRODUCT, "25.00")
        # Retail-only sale with two candidate staff members.
        self._appt(self.client_c, self.staff_a, day_offset=2)
        self._appt(self.client_c, self.staff_b, day_offset=2)
        ambiguous_sale = self._sale(self.client_c, day_offset=2)
        self._item(ambiguous_sale, SaleItem.Kind.PRODUCT, "40.00")
        # No candidate appointment at all.
        client_d = Client.objects.create(
            salon=self.salon, first_name="Dan", last_name="D"
        )
        orphan_sale = self._sale(client_d, day_offset=3)
        self._item(
            orphan_sale, SaleItem.Kind.SERVICE, "60.00", service=self.cut
        )
        # A candidate exists, but only for a different service.
        client_e = Client.objects.create(
            salon=self.salon, first_name="Eve", last_name="E"
        )
        self._appt(
            client_e, self.staff_a, day_offset=4, service=self.colour
        )
        mismatch_sale = self._sale(client_e, day_offset=4)
        self._item(
            mismatch_sale, SaleItem.Kind.SERVICE, "70.00", service=self.cut
        )

        rows = revenue_by_staff(self.salon, self.start, self.end)
        by_name = self._by_name(rows)
        self.assertEqual(
            {
                name: (row.total, row.sale_count)
                for name, row in by_name.items()
            },
            {
                "Bob": (Decimal("80.00"), 1),
                "Alice": (Decimal("25.00"), 1),
                "Unattributed": (Decimal("170.00"), 3),
            },
        )
        self.assertEqual(
            by_name["Bob"].service_revenue, Decimal("80.00")
        )
        self.assertEqual(
            by_name["Alice"].retail_revenue, Decimal("25.00")
        )
        self.assertEqual(
            by_name["Unattributed"].service_revenue, Decimal("130.00")
        )
        self.assertEqual(
            by_name["Unattributed"].retail_revenue, Decimal("40.00")
        )

    def test_line_credit_overrides_appointment_and_counts_shared_ticket_once_per_staff(self):
        self._appt(self.client_a, self.staff_a)
        sale = self._sale(self.client_a)
        self._item(sale, SaleItem.Kind.SERVICE, "65.00", service=self.cut)
        for amount in ["110.00", "45.00"]:
            line = self._item(sale, SaleItem.Kind.SERVICE, amount, service=self.colour)
            line.performed_by = self.staff_b
            line.discount_amount = Decimal("5.00")
            line.save()
        self._item(sale, SaleItem.Kind.PRODUCT, "18.00")
        rows = self._by_name(revenue_by_staff(self.salon, self.start, self.end))
        self.assertEqual(set(rows), {"Alice", "Bob"})
        self.assertEqual(rows["Alice"].service_revenue, Decimal("65.00"))
        self.assertEqual(rows["Alice"].retail_revenue, Decimal("18.00"))
        self.assertEqual(rows["Bob"].service_revenue, Decimal("145.00"))
        self.assertEqual(rows["Bob"].retail_revenue, Decimal("0.00"))
        self.assertEqual([rows[n].sale_count for n in ("Alice", "Bob")], [1, 1])

    def test_query_count_stays_flat_with_many_client_days(self):
        for index in range(12):
            client = Client.objects.create(
                salon=self.salon,
                first_name=f"Client{index}",
                last_name="Test",
            )
            staff = self.staff_a if index % 2 == 0 else self.staff_b
            day_offset = index % 7
            self._appt(client, staff, day_offset=day_offset)
            sale = self._sale(client, day_offset=day_offset)
            self._item(
                sale, SaleItem.Kind.SERVICE, "10.00", service=self.cut
            )

        with CaptureQueriesContext(connection) as captured:
            rows = revenue_by_staff(self.salon, self.start, self.end)

        self.assertEqual(sum(row.sale_count for row in rows), 12)
        self.assertLessEqual(len(captured.captured_queries), 4)
