"""The day book's load shape against a full history.

Mark's ruling, 2026-11-30, after the real Mint history landed
(18,909 appointments, 13,867 sales) and the day book froze on
his workstation: load ONE day per load, paginate by date
everywhere, never load anything the page does not need — the
week view is not important, the day must work. On a
scan-priced store (embedded NEDB) every wide queryset is a
full-table pass, so the shape of the queries IS the
performance: these tests seed a history-shaped book (years of
appointments and sales, a dozen appointments on the target
day) and pin the day book's pack and fragment to a bounded,
history-invariant cost — bounded queries, bounded rows
fetched, and exactly the requested day's entries, with the
till states the color language promises.
"""
import datetime
import re
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from checkout.models import Sale, SaleItem
from clients.models import Client, ClientNote
from saloncore.models import Salon, Service, ServiceCategory, ServicePrice, StaffLevel
from team.models import RosterPattern, StaffMember

UTC = datetime.timezone.utc
TARGET = datetime.date(2026, 11, 25)  # a Wednesday


def at(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=UTC)


class RowProbe:
    """Count rows actually fetched per table while active.

    Query counts alone cannot see a wide queryset: one query
    can carry six rows or six thousand. On the scan-priced
    store the rows are the bill, so the probe wraps the
    cursor's fetch methods and tallies what crosses the wire,
    attributed by the SQL that produced the cursor.
    """

    def __init__(self):
        self.rows = {}
        self.total = 0

    def __enter__(self):
        from django.db.backends.utils import CursorWrapper

        self._wrapper = CursorWrapper
        self._orig_execute = CursorWrapper.execute
        probe = self
        orig_execute = self._orig_execute

        def execute(cursor, sql, params=None):
            cursor._probe_sql = sql
            return orig_execute(cursor, sql, params)

        def tally(cursor, n):
            probe.total += n
            match = re.search(r'FROM "([^"]+)"', getattr(cursor, "_probe_sql", ""))
            table = match.group(1) if match else "?"
            probe.rows[table] = probe.rows.get(table, 0) + n

        # Django 5.2's CursorWrapper delegates the fetch methods
        # to the wrapped cursor via __getattr__; shadow them on
        # the class and delegate to the raw cursor explicitly.
        def fetchall(cursor, *args, **kwargs):
            rows = cursor.cursor.fetchall(*args, **kwargs)
            tally(cursor, len(rows))
            return rows

        def fetchmany(cursor, *args, **kwargs):
            rows = cursor.cursor.fetchmany(*args, **kwargs)
            tally(cursor, len(rows))
            return rows

        def fetchone(cursor, *args, **kwargs):
            row = cursor.cursor.fetchone(*args, **kwargs)
            if row is not None:
                tally(cursor, 1)
            return row

        CursorWrapper.execute = execute
        CursorWrapper.fetchall = fetchall
        CursorWrapper.fetchmany = fetchmany
        CursorWrapper.fetchone = fetchone
        return self

    def __exit__(self, *exc):
        self._wrapper.execute = self._orig_execute
        for name in ("fetchall", "fetchmany", "fetchone"):
            if name in vars(self._wrapper):
                delattr(self._wrapper, name)
        return False


class DaybookPerfTests(TestCase):
    """A history-shaped book: years of rows, one target day."""

    @classmethod
    def setUpTestData(cls):
        cls.salon = Salon.objects.create(name="Mint On The Avenue", timezone="UTC")
        cls.level = StaffLevel.objects.create(name="Level 6", salon=cls.salon)
        base_level = StaffLevel.objects.create(name="Base", salon=cls.salon)
        category = ServiceCategory.objects.create(name="Hair", salon=cls.salon)
        cls.service = Service.objects.create(
            name="Women's Haircut", category=category, service_minutes=60
        )
        for lvl in (cls.level, base_level):
            ServicePrice.objects.create(
                service=cls.service, staff_level=lvl, amount=Decimal("85.00")
            )
        cls.staff = []
        for i in range(3):
            member = StaffMember.objects.create(
                display_name=f"Stylist {i}", salon=cls.salon, staff_level=cls.level
            )
            for weekday in range(7):
                RosterPattern.objects.create(
                    staff_member=member, weekday=weekday,
                    start_time=datetime.time(9, 0), end_time=datetime.time(17, 0),
                )
            cls.staff.append(member)
        cls.clients = Client.objects.bulk_create(
            [
                Client(salon=cls.salon, first_name=f"Regular{i:02d}", last_name="Guest")
                for i in range(24)
            ]
        )
        # Fixture writes use bulk_create's documented
        # ignore_conflicts bypass of the StrictConstraints
        # guard: the guard validates every row against the
        # database (the app-layer catalog doing its job), which
        # is minutes of validation for a history-shaped fixture
        # whose rows are valid by construction. What is under
        # test here is the day book's READ shape, not the write
        # guard. No fixture row can conflict: the only unique
        # constraint in play is conditional on a non-blank
        # external id, and every fixture row leaves it blank.
        ClientNote.objects.bulk_create(
            [ClientNote(client=cls.clients[i % 24], body=f"Note {i}")
             for i in range(300)],
            ignore_conflicts=True,
        )
        cls._history()

    @classmethod
    def _history(cls, extra_appointments=0, extra_sales=0):
        """Years of appointments and sales on OTHER days.

        The target day's regulars (clients[:12]) each carry a
        deep past here, which is exactly what a wide history or
        aggregate read would drag into the day's page. The
        random pool is clients[:20]; clients[20] is kept
        pristine — the target day's one brand-new guest — no
        matter how often the history grows.
        """
        import random

        rng = random.Random(20261125)
        start = datetime.date(2023, 1, 2)
        ndays = (TARGET - start).days - 1  # never the target day
        appts = []
        total_appts = 4380 + extra_appointments
        for i in range(total_appts):
            day = start + datetime.timedelta(days=rng.randrange(ndays))
            hour = rng.randint(9, 16)
            appts.append(Appointment(
                client=rng.choice(cls.clients[:20]),
                staff_member=rng.choice(cls.staff),
                service=cls.service,
                start=at(day, hour), end=at(day, hour + 1),
                status=Appointment.Status.COMPLETED,
            ))
        for client in cls.clients[:12]:
            for j in range(120):
                day = start + datetime.timedelta(days=rng.randrange(ndays))
                hour = 9 + (j % 8)
                appts.append(Appointment(
                    client=client, staff_member=rng.choice(cls.staff),
                    service=cls.service,
                    start=at(day, hour), end=at(day, hour + 1),
                    status=Appointment.Status.COMPLETED,
                ))
        Appointment.objects.bulk_create(
            appts, batch_size=1000, ignore_conflicts=True
        )

        total_sales = 3600 + extra_sales
        per_chunk = 100
        sale_ids = []
        for chunk_start in range(0, total_sales, per_chunk):
            size = min(per_chunk, total_sales - chunk_start)
            Sale.objects.bulk_create(
                [
                    Sale(
                        salon=cls.salon, client=rng.choice(cls.clients[:20]),
                        status=rng.choices(
                            [Sale.Status.COMPLETED, Sale.Status.OPEN, Sale.Status.VOIDED],
                            weights=[85, 5, 10],
                        )[0],
                    )
                    for _ in range(size)
                ],
                ignore_conflicts=True,
            )
            # The bypass returns no ids on this backend; the
            # chunk just written is the newest `size` ids (the
            # fixture is the only writer).
            chunk_ids = list(
                Sale.objects.order_by("-id").values_list("id", flat=True)[:size]
            )[::-1]
            month_day = start + datetime.timedelta(
                days=int(ndays * chunk_start / max(total_sales, 1))
            )
            Sale.objects.filter(pk__in=chunk_ids).update(
                created_at=at(month_day, 12)
            )
            sale_ids.extend(chunk_ids)
        items = []
        for sale_id in sale_ids:
            items.append(SaleItem(
                sale_id=sale_id, kind=SaleItem.Kind.SERVICE, service=cls.service,
                description="Women's Haircut", unit_price=Decimal("45.00"),
            ))
            items.append(SaleItem(
                sale_id=sale_id, kind=SaleItem.Kind.PRODUCT, service=None,
                description="Shampoo", unit_price=Decimal("28.00"),
            ))
        SaleItem.objects.bulk_create(
            items, batch_size=1000, ignore_conflicts=True
        )

    def _target_sale(self, client, status, day=TARGET, kind="service",
                     service="svc", description="Women's Haircut",
                     product_lines=0):
        sale = Sale.objects.create(salon=self.salon, client=client, status=status)
        Sale.objects.filter(pk=sale.pk).update(created_at=at(day, 12))
        if kind == "service":
            SaleItem.objects.create(
                sale=sale, kind=SaleItem.Kind.SERVICE,
                service=self.service if service == "svc" else None,
                description=description, unit_price=Decimal("45.00"),
            )
        for _ in range(product_lines if kind == "service" else 1):
            SaleItem.objects.create(
                sale=sale, kind=SaleItem.Kind.PRODUCT, service=None,
                description="Shampoo", unit_price=Decimal("28.00"),
            )
        return sale

    def _target_day(self):
        """Twelve appointments on the target day, with the
        till stories the color language promises. Returns
        {label: appointment}."""
        made = {}
        labels = [
            "finalized", "open", "voided", "outranked", "wrong_day",
            "product_only", "regular", "plain_a", "plain_b",
            "plain_c", "plain_d",
        ]
        for i, label in enumerate(labels):
            appt = Appointment.objects.create(
                client=self.clients[i], staff_member=self.staff[i % 3],
                service=self.service,
                start=at(TARGET, 9 + (i % 7), (i % 2) * 30),
                end=at(TARGET, 10 + (i % 7), (i % 2) * 30),
                status=Appointment.Status.BOOKED,
            )
            made[label] = appt
        # The day's one brand-new guest: clients[20] has no
        # history anywhere in the book.
        made["new_client"] = Appointment.objects.create(
            client=self.clients[20], staff_member=self.staff[0],
            service=self.service,
            start=at(TARGET, 15), end=at(TARGET, 16),
            status=Appointment.Status.BOOKED,
        )
        # A serviceless snapshot booking for a regular: its
        # till story can only be read off the line's name.
        made["snapshot"] = Appointment.objects.create(
            client=self.clients[6], staff_member=self.staff[1], service=None,
            service_name="Legacy Cut",
            start=at(TARGET, 16), end=at(TARGET, 17),
            status=Appointment.Status.BOOKED,
        )
        c = self.clients
        self._target_sale(c[0], Sale.Status.COMPLETED, product_lines=40)
        self._target_sale(c[1], Sale.Status.OPEN)
        self._target_sale(c[2], Sale.Status.VOIDED)
        self._target_sale(c[3], Sale.Status.OPEN)
        self._target_sale(c[3], Sale.Status.COMPLETED)
        self._target_sale(c[4], Sale.Status.COMPLETED,
                          day=TARGET - datetime.timedelta(days=1))
        self._target_sale(c[5], Sale.Status.COMPLETED, kind="product")
        self._target_sale(c[6], Sale.Status.COMPLETED, service=None,
                          description="Legacy Cut")
        return made

    # ---- the ruling: one day per load ----

    def test_pack_carries_only_the_requested_day(self):
        made = self._target_day()
        response = self.client.get(
            reverse("webui:daybook_pack"), {"date": TARGET.isoformat()}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(list(data["days"].keys()), [TARGET.isoformat()])
        entries = {e["id"]: e for e in data["days"][TARGET.isoformat()]}
        self.assertEqual(set(entries), {a.pk for a in made.values()})
        self.assertEqual(entries[made["finalized"].pk]["sale_state"], "finalized")
        self.assertEqual(entries[made["open"].pk]["sale_state"], "open")
        self.assertEqual(entries[made["voided"].pk]["sale_state"], "")
        self.assertEqual(entries[made["outranked"].pk]["sale_state"], "finalized")
        self.assertEqual(entries[made["wrong_day"].pk]["sale_state"], "")
        self.assertEqual(entries[made["product_only"].pk]["sale_state"], "")
        self.assertEqual(entries[made["snapshot"].pk]["sale_state"], "finalized")
        # First-visit truth survives the batching: the regular
        # is not new, the day's one history-less guest is.
        self.assertFalse(entries[made["finalized"].pk]["is_new"])
        self.assertTrue(entries[made["new_client"].pk]["is_new"])

    def test_pack_cost_is_bounded_and_history_invariant(self):
        made = self._target_day()
        url = reverse("webui:daybook_pack")
        with CaptureQueriesContext(connection) as first_queries:
            with RowProbe() as first_rows:
                first = self.client.get(url, {"date": TARGET.isoformat()}).json()
        # Grow the history by half again — none of it on the
        # target day — and the day's pack must not notice: same
        # entries, same query count, same rows fetched.
        self._history(extra_appointments=2200, extra_sales=1800)
        with CaptureQueriesContext(connection) as second_queries:
            with RowProbe() as second_rows:
                second = self.client.get(url, {"date": TARGET.isoformat()}).json()
        self.assertEqual(first["days"], second["days"])
        self.assertEqual(len(first_queries), len(second_queries))
        self.assertEqual(first_rows.total, second_rows.total)
        self.assertLessEqual(
            len(second_queries), 45,
            f"pack ran {len(second_queries)} queries for one day",
        )
        # The day's sales are a handful; the sales and items
        # tables must contribute only the day's own rows.
        self.assertLessEqual(second_rows.rows.get("checkout_sale", 0), 12)
        self.assertLessEqual(second_rows.rows.get("checkout_saleitem", 0), 12)

    def test_fragment_cost_is_history_invariant(self):
        self._target_day()
        url = reverse("webui:daybook_fragment")
        with CaptureQueriesContext(connection) as first_queries:
            with RowProbe() as first_rows:
                response = self.client.get(url, {"date": TARGET.isoformat()})
        self.assertEqual(response.status_code, 200)
        self._history(extra_appointments=2200, extra_sales=1800)
        with CaptureQueriesContext(connection) as second_queries:
            with RowProbe() as second_rows:
                response = self.client.get(url, {"date": TARGET.isoformat()})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(first_queries), len(second_queries))
        self.assertEqual(first_rows.total, second_rows.total)
        # The appointments table is the history-shaped one: the
        # day page may touch the day's rows, the day's clients'
        # aggregates (one row each) and six history rows per
        # client — never the clients' whole pasts. Twelve
        # clients x ~270 past visits would be thousands.
        self.assertLessEqual(
            second_rows.rows.get("bookings_appointment", 0), 250,
            f"fragment fetched {second_rows.rows.get('bookings_appointment', 0)} "
            "appointment rows for one day",
        )

    def test_sale_states_cost_two_queries_however_busy_the_day(self):
        from bookings.daybook import blocks_for_day

        self._target_day()
        with CaptureQueriesContext(connection) as captured:
            columns = blocks_for_day(self.salon, TARGET)
        sale_queries = [
            q for q in captured.captured_queries
            if '"checkout_sale"' in q["sql"]
        ]
        item_queries = [
            q for q in captured.captured_queries
            if '"checkout_saleitem"' in q["sql"]
        ]
        self.assertEqual(len(sale_queries), 1)
        self.assertEqual(len(item_queries), 1)
        states = {
            block.appointment_id: block.sale_state
            for column in columns for block in column.blocks
        }
        self.assertEqual(len(states), 13)
