"""Live floor (LF-1): the day book refreshes live WITHOUT a
reload. The poll re-fetches the EXISTING day-book pack endpoint
on an interval, classifies what changed through the pure
diffDayEntries seam, and applies added / updated / removed
blocks to the DOM in place through syncFromModel — the layout
is never torn down and the page never reloads. Polling pauses
while the tab is hidden: the timer is stopped outright, and
showing the tab again polls at once and restarts it.

These tests pin that contract in the shipped sources, the way
this codebase pins its JavaScript contracts, execute the diff
seam for real under node when node is on the box, and verify
the pack endpoint's stamp contract the poll relies on. No new
models and no salon-entered data: there is nothing here for
salon_data to export.
"""

import datetime
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment
from webui.tests import WebuiTestBase

STATIC = Path(__file__).resolve().parent / "static" / "webui"


def read_js():
    return (STATIC / "webui.js").read_text(encoding="utf-8")


def span(js, start_marker, end_marker):
    start = js.index(start_marker)
    return js[start:js.index(end_marker, start)]


class LiveFloorPollWiringTests(TestCase):
    def setUp(self):
        self.js = read_js()
        self.poll = span(self.js, "function pollPack()", "/* Live floor polling runs only")

    def test_poll_fetches_the_existing_pack_endpoint_with_its_stamp(self):
        # The same endpoint the day book already loads from —
        # no new endpoint, and the stamp rides along so an
        # unchanged day answers {"changed": false} cheaply.
        self.assertIn('"/daybook/pack/?date="', self.poll)
        self.assertIn('"&stamp="', self.poll)
        self.assertIn("fetch(url, { signal: controller.signal })", self.poll)

    def test_poll_interval_is_the_live_floor_cadence(self):
        self.assertIn("var LIVE_FLOOR_POLL_MS = 25000;", self.js)
        start = span(self.js, "function startPolling()", "function stopPolling()")
        self.assertIn("setInterval(pollPack, LIVE_FLOOR_POLL_MS)", start)

    def test_the_poll_path_never_reloads_the_page(self):
        self.assertNotIn("location.reload", self.poll)
        sync = span(self.js, "function syncFromModel()", "function refreshRailData")
        self.assertNotIn("location.reload", sync)

    def test_poll_snapshots_before_the_build_and_diffs_after(self):
        self.assertLess(
            self.poll.index("snapshotDayEntries("),
            self.poll.index("buildModel(data, requestedDate)"),
        )
        self.assertLess(
            self.poll.index("buildModel(data, requestedDate)"),
            self.poll.index("pollChange = diffDayEntries("),
        )

    def test_poll_still_guards_pending_before_touching_the_model(self):
        # The chain law's discipline, restated for the live
        # floor: undrained local plays are never adopted over.
        self.assertLess(
            self.poll.index("storePending"),
            self.poll.index("buildModel(data, requestedDate)"),
        )

    def test_reconcile_applies_the_diff_in_place(self):
        sync = span(self.js, "function syncFromModel()", "function refreshRailData")
        self.assertIn("var change = pollChange;", sync)
        self.assertIn("change.removed.forEach", sync)
        # A vanished block is removed by its own id, in place.
        self.assertIn("'.appt-block[data-appt=\"' + id + '\"]'", sync)
        self.assertIn("window.OpenSalonLiveFloor.lastChange = change;", sync)

    def test_the_seam_is_exposed_for_tests(self):
        self.assertIn("window.OpenSalonLiveFloor = {", self.js)
        self.assertIn("diffDayEntries: diffDayEntries,", self.js)
        self.assertIn("snapshotDayEntries: snapshotDayEntries,", self.js)


class LiveFloorDiffSeamTests(TestCase):
    def setUp(self):
        self.js = read_js()

    def test_diff_classifies_added_updated_and_removed(self):
        diff = span(
            self.js,
            "function diffDayEntries(prevEntries, nextEntries)",
            "function snapshotDayEntries",
        )
        self.assertIn("added.push(e)", diff)
        self.assertIn("updated.push(e)", diff)
        self.assertIn("removed.push(e.id)", diff)
        # The compared fields are the ones a block's paint is
        # made of: seat, time, status, and the card's words.
        for field in (
            "staff_id", "start_min", "end_min", "status", "cat",
            "client", "service", "price_label", "amount", "is_new",
        ):
            self.assertIn('"%s"' % field, self.js)

    def test_snapshot_copies_so_in_place_store_writes_cannot_rewrite_it(self):
        snap = span(
            self.js,
            "function snapshotDayEntries(entries)",
            "window.OpenSalonLiveFloor = {",
        )
        self.assertIn("Object.assign({}, e)", snap)


NODE_HARNESS = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const seam = src.slice(
  src.indexOf('var LIVE_FLOOR_POLL_MS'),
  src.indexOf('window.OpenSalonLiveFloor = {')
);
const window = {};
eval(seam + '\nwindow.OpenSalonLiveFloor = { diffDayEntries, snapshotDayEntries, pollMs: LIVE_FLOOR_POLL_MS };');
const lf = window.OpenSalonLiveFloor;
const base = [
  { id: 1, staff_id: 10, start_min: 540, end_min: 600, status: 'booked', cat: 'cut', client: 'A', service: 'Cut', price_label: '$50', amount: '50', is_new: false },
  { id: 2, staff_id: 11, start_min: 600, end_min: 660, status: 'booked', cat: 'color', client: 'B', service: 'Color', price_label: '$80', amount: '80', is_new: false },
  { id: 3, staff_id: 10, start_min: 700, end_min: 760, status: 'booked', cat: 'cut', client: 'C', service: 'Cut', price_label: '$50', amount: '50', is_new: false },
];
function eq(name, cond) { if (!cond) { console.error('FAIL ' + name); process.exit(1); } }
let d = lf.diffDayEntries(base, base.map(e => ({ ...e })));
eq('unchanged', d.added.length === 0 && d.updated.length === 0 && d.removed.length === 0);
d = lf.diffDayEntries(base, [...base, { ...base[0], id: 4 }]);
eq('added', d.added.length === 1 && d.added[0].id === 4);
d = lf.diffDayEntries(base, base.slice(0, 2));
eq('removed', d.removed.length === 1 && d.removed[0] === 3);
d = lf.diffDayEntries(base, base.map(e => e.id === 2 ? { ...e, start_min: 615, status: 'arrived' } : { ...e }));
eq('updated', d.updated.length === 1 && d.updated[0].id === 2);
const snap = lf.snapshotDayEntries(base);
base[0].start_min = 999;
d = lf.diffDayEntries(snap, base);
eq('snapshot isolation', d.updated.length === 1 && d.updated[0].id === 1);
eq('pollMs', lf.pollMs === 25000);
console.log('live floor seam ok');
"""


@unittest.skipUnless(shutil.which("node"), "node not on this box")
class LiveFloorDiffExecutionTests(TestCase):
    def test_the_shipped_diff_seam_classifies_for_real(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = Path(tmp) / "harness.js"
            harness.write_text(NODE_HARNESS, encoding="utf-8")
            result = subprocess.run(
                ["node", str(harness), str(STATIC / "webui.js")],
                capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("live floor seam ok", result.stdout)


class LiveFloorHiddenPauseTests(TestCase):
    def setUp(self):
        self.js = read_js()
        self.block = span(self.js, "var pollTimer = null;", "bindBook();")

    def test_start_polling_refuses_a_hidden_tab_and_a_live_timer(self):
        start = span(self.js, "function startPolling()", "function stopPolling()")
        self.assertIn("if (pollTimer !== null || document.hidden) return;", start)

    def test_stop_polling_clears_the_interval(self):
        stop = span(
            self.js, "function stopPolling()",
            "window.OpenSalonLiveFloor.startPolling = startPolling;",
        )
        self.assertIn("clearInterval(pollTimer);", stop)
        self.assertIn("pollTimer = null;", stop)

    def test_visibility_change_pauses_then_resumes_with_a_poll(self):
        handler = self.block[
            self.block.index('document.addEventListener("visibilitychange"'):
        ]
        self.assertIn("if (document.hidden) {", handler)
        self.assertLess(handler.index("stopPolling();"), handler.index("pollPack();"))
        self.assertLess(handler.index("pollPack();"), handler.index("startPolling();"))

    def test_poll_pack_itself_still_refuses_a_hidden_tab(self):
        poll = span(self.js, "function pollPack()", "/* Live floor polling runs only")
        self.assertIn("if (pollBusy || document.hidden) return;", poll)


NAVIGATION_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const requests = {};
const landed = [];
const window = {location: {href: ''}};
const hotCache = {};
let currentDate = '2026-12-01';
let navigationDate = null;
let navigationTicket = 0;
let navigationAbort = null;
function fetchFragment(date, signal) {
  return new Promise((resolve, reject) => { requests[date] = {resolve, reject, signal}; });
}
function swapTo(date) { currentDate = date; landed.push(date); }
eval(src.slice(src.indexOf('function goTo(iso, push)'), src.indexOf('if (layoutEl && layoutEl.dataset.date')) +
     '\nglobalThis.navigate = goTo;');

async function main() {
  navigate('2026-12-02', true);
  navigate('2026-12-03', true);
  assert.equal(requests['2026-12-02'].signal.aborted, true);
  requests['2026-12-03'].resolve();
  await new Promise(setImmediate);
  requests['2026-12-02'].resolve();
  await new Promise(setImmediate);
  assert.deepEqual(landed, ['2026-12-03']);

  navigate('2026-12-04', true);
  navigate('2026-12-03', true);
  assert.equal(requests['2026-12-04'].signal.aborted, true);
  requests['2026-12-04'].reject(new Error('too late'));
  await new Promise(setImmediate);
  assert.equal(window.location.href, '');
  assert.deepEqual(landed, ['2026-12-03']);
}
main().catch(error => { console.error(error); process.exitCode = 1; });
"""


RAIL_REFRESH_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const requests = [];
const rendered = [];
const document = {getElementById() { return null; }};
let layoutEl = {dataset: {date: '2026-12-01', fragment: '/daybook/fragment/'}};
let appointment = '1';
const railEl = {getAttribute() { return appointment; }};
let payloads = {existing: true};

function fetch(url) {
  return new Promise(resolve => {
    requests.push({url, send(body) { resolve({ok: true, text: () => Promise.resolve(body)}); }});
  });
}

class DOMParser {
  parseFromString(body) {
    return {getElementById(id) { return id === 'rail-data' ? {textContent: body} : null; }};
  }
}

function renderRail(data) { rendered.push(data); }
eval(src.slice(src.indexOf('var railRequest = 0;'), src.indexOf('function applyMove(')) +
     '\nglobalThis.refresh = refreshRailData;');

async function main() {
  refresh('1');
  assert.equal(requests[0].url, '/daybook/fragment/?date=2026-12-01');
  layoutEl = {dataset: {date: '2026-12-02', fragment: '/daybook/fragment/'}};
  requests[0].send('{"1":{"stale":true}}');
  await new Promise(setImmediate);
  assert.deepEqual(payloads, {existing: true});

  refresh('1');
  assert.equal(requests[1].url, '/daybook/fragment/?date=2026-12-02');
  appointment = '2';
  requests[1].send('{"1":{"fresh":true},"2":{"selected":true}}');
  await new Promise(setImmediate);
  assert.deepEqual(payloads, {'1': {fresh: true}, '2': {selected: true}});
  assert.deepEqual(rendered, []);
}
main().catch(error => { console.error(error); process.exitCode = 1; });
"""


@unittest.skipUnless(shutil.which("node"), "node not on this box")
class LiveFloorDateNavigationTests(TestCase):
    def run_harness(self, source):
        with tempfile.TemporaryDirectory() as tmp:
            harness = Path(tmp) / "navigation.js"
            harness.write_text(source, encoding="utf-8")
            result = subprocess.run(
                ["node", str(harness), str(STATIC / "webui.js")],
                capture_output=True, text=True, timeout=10,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_old_navigation_responses_do_not_paint_or_redirect(self):
        self.run_harness(NAVIGATION_HARNESS)

    def test_delayed_rail_response_respects_date_and_current_selection(self):
        self.run_harness(RAIL_REFRESH_HARNESS)


class LiveFloorPackEndpointTests(WebuiTestBase):
    def test_fragment_payloads_are_part_of_the_swapped_layout(self):
        result = self.client.get(
            reverse("webui:daybook_fragment"), {"date": "2026-11-02"},
        ).content.decode()
        # The slot popup is a sibling of book-layout and is not replaced by swapTo.
        popup = result.index('id="slotPop"')
        for script in ('id="rail-data"', 'id="checkout-staff"'):
            self.assertLess(result.index(script), popup)

    def test_the_stamp_contract_the_poll_relies_on(self):
        appt = Appointment.objects.create(
            client=self.person,
            staff_member=self.member,
            service=self.service,
            start=timezone.make_aware(datetime.datetime(2026, 11, 2, 10, 0)),
            end=timezone.make_aware(datetime.datetime(2026, 11, 2, 11, 0)),
            status="confirmed",
        )
        url = reverse("webui:daybook_pack") + "?date=2026-11-02"
        data = self.client.get(url).json()
        self.assertIn(appt.pk, [e["id"] for e in data["days"]["2026-11-02"]])
        # Same stamp back: the poll's cheap no-change answer.
        # (Params go through the client's encoder, as the
        # browser's encodeURIComponent does — the version
        # carries a "+" that a raw concatenation would lose.)
        quiet = self.client.get(
            reverse("webui:daybook_pack"),
            {"date": "2026-11-02", "stamp": data["version"]},
        ).json()
        self.assertEqual(quiet, {"changed": False, "version": data["version"]})
        # A write moves the version, and the next poll's pack
        # carries the updated entry the diff will classify.
        response = self.client.post(
            reverse("webui:daybook_apply"),
            data=json.dumps(
                {"ops": [{"kind": "status", "id": appt.pk, "status": "arrived"}]}
            ),
            content_type="application/json",
        )
        self.assertTrue(response.json()["ok"])
        fresh = self.client.get(url).json()
        self.assertNotEqual(fresh["version"], data["version"])
        entry = [e for e in fresh["days"]["2026-11-02"] if e["id"] == appt.pk][0]
        self.assertEqual(entry["status"], "arrived")
