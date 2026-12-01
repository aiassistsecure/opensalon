"""The day book's color language, and the toggles that feed it.

Mark's live findings, 2026-11-30, testing the real Mint book on
his workstation:

1. Toggle check-in or no-show, click away, click back — the
   toggle read untoggled, and a no-showed appointment vanished
   from the book. His ruling: a no-show STAYS on the day book
   and its block turns RED. The round trips below pin the
   server's half of that contract at the HTTP level: POST the
   toggle through the real endpoints (the single-op status
   endpoint and the store's batch drain), re-GET the fragment
   and the pack, and the block is still there carrying its new
   status. (On the server these passed even before this change
   — the vanish was never the feed's doing; the missing piece
   was that no-show had no red face to land on, only a red dot
   on its icon. These tests now stand as the regression pins.)

2. The block's color tells the appointment's story at a
   glance:
     booked / confirmed — the calm category pastel (no face);
     arrived — warm gold, she is in the building;
     in service — the gold family, deeper, the chair working;
     no_show — RED, and the block stays;
     at checkout (a sale open at the till) — GREY;
     transaction finalized (the sale settled) — GREEN.
   The till half rides on the block's ``sale_state`` (see
   bookings.daybook): "" / "open" / "finalized", read off the
   day's sales for the client. A deferred tender settles the
   sale without moving the appointment, so finalized is a
   sale fact, never a status guess.
"""
import datetime
import json
from decimal import Decimal
from pathlib import Path

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from checkout.godaddy import GoDaddyTransactionData, reconcile_godaddy
from checkout.models import Payment, Sale
from webui.tests import WebuiTestBase

DAY = "2026-11-02"  # a Monday


class TogglePersistenceTests(WebuiTestBase):
    """The toggle round trips: POST, re-read, still there."""

    def _appt(self, status="booked", hour=10):
        return Appointment.objects.create(
            client=self.person,
            staff_member=self.member,
            service=self.service,
            start=timezone.make_aware(datetime.datetime(2026, 11, 2, hour, 0)),
            end=timezone.make_aware(datetime.datetime(2026, 11, 2, hour + 1, 0)),
            status=status,
        )

    def _post(self, url_name, payload):
        return self.client.post(
            reverse(url_name),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def _fragment_html(self):
        return self.client.get(
            reverse("webui:daybook_fragment"), {"date": DAY}
        ).content.decode()

    def _pack_entry(self, appt_id):
        pack = self.client.get(
            reverse("webui:daybook_pack"), {"date": DAY}
        ).json()
        entries = [e for e in pack["days"][DAY] if e["id"] == appt_id]
        return entries[0] if entries else None

    def test_no_show_toggle_persists_and_the_block_stays_red(self):
        appt = self._appt()
        response = self._post(
            "webui:daybook_status",
            {"appointment_id": appt.pk, "status": "no_show"},
        )
        self.assertEqual(response.status_code, 200)
        appt.refresh_from_db()
        self.assertEqual(appt.status, "no_show")
        html = self._fragment_html()
        # Still on the book — NOT vanished the way a cancel is —
        # and wearing the red face.
        self.assertIn(f'data-appt="{appt.pk}"', html)
        self.assertIn("st-no_show", html)
        entry = self._pack_entry(appt.pk)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["status"], "no_show")

    def test_cancelled_block_really_does_leave_the_book(self):
        # The contrast case: cancelled is the one status the
        # feed excludes, by design, before and after this work.
        appt = self._appt()
        self._post(
            "webui:daybook_status",
            {"appointment_id": appt.pk, "status": "cancelled"},
        )
        appt.refresh_from_db()
        self.assertEqual(appt.status, "cancelled")
        self.assertNotIn(f'data-appt="{appt.pk}"', self._fragment_html())
        self.assertIsNone(self._pack_entry(appt.pk))

    def test_check_in_toggle_persists(self):
        appt = self._appt()
        response = self._post(
            "webui:daybook_status",
            {"appointment_id": appt.pk, "status": "arrived"},
        )
        self.assertEqual(response.status_code, 200)
        appt.refresh_from_db()
        self.assertEqual(appt.status, "arrived")
        html = self._fragment_html()
        self.assertIn(f'data-appt="{appt.pk}"', html)
        self.assertIn("st-arrived", html)
        entry = self._pack_entry(appt.pk)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["status"], "arrived")

    def test_no_show_through_the_batch_drain_persists(self):
        # The embedded store's write path: ops drain into
        # daybook_apply, not the single-op endpoint.
        appt = self._appt()
        response = self._post(
            "webui:daybook_apply",
            {"ops": [{"kind": "status", "id": appt.pk, "status": "no_show"}]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["results"][0]["ok"])
        appt.refresh_from_db()
        self.assertEqual(appt.status, "no_show")
        self.assertIn(f'data-appt="{appt.pk}"', self._fragment_html())
        entry = self._pack_entry(appt.pk)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["status"], "no_show")

    def test_imported_checked_in_toggles_back_to_booked(self):
        # The Mint importer maps Phorest CHECKED_IN -> arrived;
        # an imported arrival must un-check-in like any other.
        appt = self._appt(status="arrived")
        response = self._post(
            "webui:daybook_status",
            {"appointment_id": appt.pk, "status": "booked"},
        )
        self.assertEqual(response.status_code, 200)
        appt.refresh_from_db()
        self.assertEqual(appt.status, "booked")
        self.assertIn(f'data-appt="{appt.pk}"', self._fragment_html())


class _FakeGoDaddyClient:
    def __init__(self, transactions):
        self._transactions = transactions

    def list_transactions(self):
        return list(self._transactions)


class ColorLanguageFlowTests(WebuiTestBase):
    """One visit walks the whole language through the real
    endpoints: booked -> arrived (gold) -> in service (deep
    gold) -> GoDaddy checkout (grey) -> reconciled (green).
    A second visit prepays from booked and lands green at once.
    Appointments sit on the real today so the till's sales —
    stamped with the real now — share their day, as in life."""

    def _today_appt(self, status="booked", hour=10):
        today = timezone.localdate()
        return Appointment.objects.create(
            client=self.person,
            staff_member=self.member,
            service=self.service,
            start=timezone.make_aware(
                datetime.datetime(today.year, today.month, today.day, hour, 0)
            ),
            end=timezone.make_aware(
                datetime.datetime(today.year, today.month, today.day, hour + 1, 0)
            ),
            status=status,
        )

    def _today(self):
        return timezone.localdate().isoformat()

    def _post(self, url_name, payload):
        return self.client.post(
            reverse(url_name),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def _fragment_html(self):
        return self.client.get(
            reverse("webui:daybook_fragment"), {"date": self._today()}
        ).content.decode()

    def _pack_entry(self, appt_id):
        pack = self.client.get(
            reverse("webui:daybook_pack"), {"date": self._today()}
        ).json()
        entries = [e for e in pack["days"][self._today()] if e["id"] == appt_id]
        return entries[0] if entries else None

    def _block_html(self, html, appt_id):
        import re

        match = re.search(
            r'<article class="appt-block[^"]*"[^>]*data-appt="%d"' % appt_id,
            html,
        )
        return match.group(0) if match else ""

    def test_the_visit_walks_the_whole_language(self):
        appt = self._today_appt()
        # Booked: the calm pastel — no status face, no till face.
        block = self._block_html(self._fragment_html(), appt.pk)
        self.assertTrue(block)
        self.assertNotIn("st-checkout", block)
        self.assertNotIn("st-finalized", block)
        self.assertEqual(self._pack_entry(appt.pk)["sale_state"], "")

        # Checked in: gold.
        self._post(
            "webui:daybook_status",
            {"appointment_id": appt.pk, "status": "arrived"},
        )
        block = self._block_html(self._fragment_html(), appt.pk)
        self.assertIn("st-arrived", block)

        # In service: the deeper gold.
        self._post(
            "webui:daybook_status",
            {"appointment_id": appt.pk, "status": "in_service"},
        )
        block = self._block_html(self._fragment_html(), appt.pk)
        self.assertIn("st-in_service", block)

        # At checkout: the GoDaddy button parks the ticket —
        # sale open, payment pending, appointment unmoved —
        # and the block goes grey.
        response = self._post(
            "webui:daybook_checkout",
            {"appointment_id": appt.pk, "method": "godaddy", "products": []},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["pending"])
        sale = Sale.objects.get(pk=response.json()["sale_id"])
        self.assertEqual(sale.status, Sale.Status.OPEN)
        block = self._block_html(self._fragment_html(), appt.pk)
        self.assertIn("st-checkout", block)
        self.assertNotIn("st-finalized", block)
        self.assertEqual(self._pack_entry(appt.pk)["sale_state"], "open")

        # The charge lands; the reconciler settles the ticket
        # and completes the exact appointment linked to it.
        charge = GoDaddyTransactionData(
            transaction_id="txn-walk-1",
            type="AUTHORIZE",
            status="COMPLETED",
            amount=Decimal("85.00"),
            occurred_at=timezone.now(),
            entry_method="CL_ICC",
        )
        report = reconcile_godaddy(self.salon, client=_FakeGoDaddyClient([charge]))
        self.assertEqual(len(report.matched), 1)
        sale.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.COMPLETED)
        appt.refresh_from_db()
        self.assertEqual(appt.status, "completed")
        block = self._block_html(self._fragment_html(), appt.pk)
        self.assertIn("st-finalized", block)
        self.assertNotIn("st-checkout", block)
        entry = self._pack_entry(appt.pk)
        self.assertEqual(entry["sale_state"], "finalized")
        self.assertEqual(entry["status"], "completed")

    @override_settings(DAYBOOK_DEFER_TILL=True)
    def test_first_paint_skips_sales_and_full_details_still_resolve_them(self):
        appt = self._today_appt()
        sale = self._post("webui:daybook_checkout", {
            "appointment_id": appt.pk, "method": "godaddy", "products": [],
        })
        self.assertEqual(sale.status_code, 200)
        for route in ("webui:daybook", "webui:daybook_fragment"):
            with CaptureQueriesContext(connection) as queries:
                page = self.client.get(reverse(route), {"date": self._today()})
            self.assertContains(page, "data-till-pending")
            self.assertContains(page, f'data-appt="{appt.pk}"')
            self.assertFalse(any('FROM "checkout_sale"' in q["sql"] for q in queries))
        self.assertEqual(self._pack_entry(appt.pk)["sale_state"], "open")
        sync = self.client.get(reverse("webui:daybook"), {"date": self._today(), "till": "full"})
        self.assertContains(sync, "st-checkout")
        self.assertNotContains(sync, "data-till-pending")

    def test_embedded_idle_poll_and_sale_only_write(self):
        self._today_appt()
        url = reverse("webui:daybook_pack")
        params = {"date": self._today(), "live": "1"}
        first = self.client.get(url, params).json()
        if not first["proof"]:
            self.skipTest("requires an exclusive native embedded database")
        params.update(proof=first["proof"], stamp=first["version"])
        with self.assertNumQueries(0):
            same = self.client.get(url, params)
        self.assertFalse(same.json()["changed"])
        Sale.objects.create(salon=self.salon, client=self.person)
        fresh = self.client.get(url, params).json()
        self.assertTrue(fresh["changed"])
        self.assertNotEqual(fresh["proof"], first["proof"])

    def test_prepay_from_booked_lands_green(self):
        # Mark's prepay: a booked guest settles before anyone
        # checks her in. Cash finalizes on the spot.
        appt = self._today_appt(hour=13)
        response = self._post(
            "webui:daybook_checkout",
            {"appointment_id": appt.pk, "method": "cash", "products": []},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["ok"])
        appt.refresh_from_db()
        self.assertEqual(appt.status, "completed")
        block = self._block_html(self._fragment_html(), appt.pk)
        self.assertIn("st-finalized", block)
        self.assertEqual(self._pack_entry(appt.pk)["sale_state"], "finalized")


class ColorLanguageSourceTests(TestCase):
    """The faces and the paint, pinned in the sources the way
    this codebase pins its client law."""

    def setUp(self):
        root = Path(__file__).parent
        self.css = (root / "static" / "webui" / "webui.css").read_text()
        self.js = (root / "static" / "webui" / "webui.js").read_text()
        self.block_html = (
            root / "templates" / "webui" / "_block.html"
        ).read_text()

    def test_every_face_has_a_rule(self):
        for face in ("st-arrived", "st-in_service", "st-no_show",
                     "st-checkout", "st-finalized"):
            self.assertIn(f".appt-block.{face}", self.css)
            self.assertIn(f".page-light .appt-block.{face}", self.css)

    def test_no_show_face_is_red(self):
        rule = self.css.split(".appt-block.st-no_show {")[1].split("}")[0]
        self.assertIn("#e05252", rule)
        self.assertIn("#b02a2a", rule)

    def test_the_paint_swaps_till_classes_with_the_entry(self):
        self.assertIn("function saleClassOf(entry)", self.js)
        self.assertIn('entry.sale_state === "open"', self.js)
        self.assertIn('entry.sale_state === "finalized"', self.js)
        self.assertIn("el.dataset.saleClass", self.js)

    def test_the_server_block_carries_the_till_classes(self):
        self.assertIn('block.sale_state == "open"', self.block_html)
        self.assertIn('block.sale_state == "finalized"', self.block_html)
        self.assertIn("st-checkout", self.block_html)
        self.assertIn("st-finalized", self.block_html)
