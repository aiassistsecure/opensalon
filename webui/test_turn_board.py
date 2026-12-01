"""FT-3: the FREE TURN board on the day book.

The board shows today's walk-in queue in arrival order and each
eligible member's turns taken today. Its per-entry actions are
the desk's form posts: seat, pass, left, done — each landing
only from a status the board offers it for. Call next is the
rotation's button and only renders when the salon has turn
rotation on (it defaults off); when it runs, a guest's requested
stylist locks the entry to that stylist.
"""

import datetime

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment, TurnEntry
from saloncore.models import Salon, Service, ServiceCategory
from team.models import RosterPattern, StaffMember


class TurnBoardTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(
            name="Example Salon", timezone="UTC", turn_rotation_enabled=True)
        self.today = timezone.now().date()
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist One")
        self.staff2 = StaffMember.objects.create(
            salon=self.salon, display_name="Stylist Two")
        cat = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=cat, name="Haircut", service_minutes=45)
        for member in (self.staff, self.staff2):
            RosterPattern.objects.create(
                staff_member=member, weekday=self.today.weekday(),
                start_time=datetime.time(9, 0),
                end_time=datetime.time(17, 0))

    def _entry(self, guest_name="Walk-in Guest", **kw):
        kw.setdefault("salon", self.salon)
        return TurnEntry.objects.create(guest_name=guest_name, **kw)

    def _board(self, **params):
        return self.client.get(reverse("webui:daybook"), params)

    def test_board_turn_queries_do_not_grow_with_the_floor(self):
        # The board's fairness facts come from one grouped pass:
        # however many stylists are rostered, the page pays the
        # same number of turn-entry and roster queries. The calendar
        # already resolved which members are working.
        def turn_and_roster_queries():
            with CaptureQueriesContext(connection) as ctx:
                self._board()
            return sum(
                1 for q in ctx.captured_queries
                if any(table in q["sql"] for table in (
                    '"bookings_turnentry"', '"team_shiftoverride"', '"team_rosterpattern"'
                ))
            )

        self._entry("Seated", assigned_staff=self.staff,
                    status=TurnEntry.Status.IN_SERVICE)
        two_members = turn_and_roster_queries()
        for i in range(3):
            member = StaffMember.objects.create(
                salon=self.salon, display_name=f"Stylist Extra {i}")
            RosterPattern.objects.create(
                staff_member=member, weekday=self.today.weekday(),
                start_time=datetime.time(9, 0),
                end_time=datetime.time(17, 0))
        self.assertEqual(turn_and_roster_queries(), two_members)

    # --- rendering ---------------------------------------------------

    def test_board_shows_queue_in_arrival_order(self):
        self._entry("First Guest", service=self.service,
                    requested_staff=self.staff2)
        self._entry("Second Guest")
        self._entry("Already Gone", status=TurnEntry.Status.LEFT)
        resp = self._board()
        self.assertContains(resp, "FREE TURN")
        self.assertContains(resp, "Haircut")
        self.assertContains(resp, "asked for Stylist Two")
        body = resp.content.decode()
        self.assertLess(body.index("First Guest"), body.index("Second Guest"))
        self.assertNotIn("Already Gone", body)

    def test_board_shows_next_up_and_fairness_counters(self):
        self._entry("Served", assigned_staff=self.staff,
                    status=TurnEntry.Status.DONE)
        self._entry("Waiting Guest")
        resp = self._board()
        # Stylist One already took a turn, so the rotation puts
        # Stylist Two next; both counters are on the board.
        self.assertContains(resp, "Call next · Stylist Two")
        self.assertContains(resp, "Turns taken today")
        board = resp.context["turn_board"]
        taken = {c["member"].pk: c["taken"] for c in board["counters"]}
        self.assertEqual(taken[self.staff.pk], 1)
        self.assertEqual(taken[self.staff2.pk], 0)
        self.assertEqual(board["next_up_name"], "Stylist Two")

    def test_board_only_on_todays_book(self):
        self._entry("Waiting Guest")
        tomorrow = self.today + datetime.timedelta(days=1)
        resp = self._board(date=tomorrow.isoformat())
        self.assertNotContains(resp, "FREE TURN")

    def test_floor_shows_called_and_in_service(self):
        self._entry("Called Guest", status=TurnEntry.Status.CALLED,
                    assigned_staff=self.staff)
        self._entry("Seated Guest", status=TurnEntry.Status.IN_SERVICE,
                    assigned_staff=self.staff2)
        resp = self._board()
        self.assertContains(resp, "Called Guest")
        self.assertContains(resp, "Seated Guest")
        self.assertContains(resp, "with Stylist One")

    # --- actions -----------------------------------------------------

    def test_call_next_assigns_by_rotation(self):
        self._entry("Served", assigned_staff=self.staff,
                    status=TurnEntry.Status.DONE)
        entry = self._entry("Waiting Guest")
        resp = self.client.post(reverse("webui:daybook_turn_call_next"))
        self.assertEqual(resp.status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.CALLED)
        self.assertEqual(entry.assigned_staff, self.staff2)
        self.assertIsNotNone(entry.called_at)

    def test_call_next_locked_to_requested_stylist(self):
        self._entry("Served", assigned_staff=self.staff,
                    status=TurnEntry.Status.DONE)
        entry = self._entry("Waiting Guest", requested_staff=self.staff)
        resp = self.client.post(reverse("webui:daybook_turn_call_next"))
        self.assertEqual(resp.status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.CALLED)
        self.assertEqual(entry.assigned_staff, self.staff)

    # --- rotation off (the default) ---------------------------------

    def _rotation_off(self):
        self.salon.turn_rotation_enabled = False
        self.salon.save(update_fields=["turn_rotation_enabled"])

    def test_board_hides_call_next_when_rotation_off(self):
        self._rotation_off()
        self._entry("Waiting Guest")
        resp = self._board()
        self.assertNotContains(resp, "Call next")
        self.assertNotContains(resp, "next up")
        self.assertContains(
            resp, "Turn rotation is off — guests are seated from the queue.")
        # Counters stay visible in both modes.
        self.assertContains(resp, "Turns taken today")
        board = resp.context["turn_board"]
        self.assertFalse(board["rotation_enabled"])
        self.assertEqual(board["next_up_name"], "")

    def test_call_next_post_is_a_no_op_when_rotation_off(self):
        self._rotation_off()
        entry = self._entry("Waiting Guest")
        resp = self.client.post(reverse("webui:daybook_turn_call_next"))
        self.assertEqual(resp.status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.WAITING)
        self.assertIsNone(entry.assigned_staff)

    def test_call_next_empty_queue_is_a_no_op(self):
        resp = self.client.post(reverse("webui:daybook_turn_call_next"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(TurnEntry.objects.count(), 0)

    def test_seat_sets_in_service_and_seated_at(self):
        entry = self._entry("Called Guest", status=TurnEntry.Status.CALLED,
                            assigned_staff=self.staff)
        resp = self.client.post(
            reverse("webui:daybook_turn_action", args=[entry.pk]),
            {"action": "seat"})
        self.assertEqual(resp.status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.IN_SERVICE)
        self.assertIsNotNone(entry.seated_at)

    def test_pass_and_left_from_waiting(self):
        passed = self._entry("Pass Guest")
        left = self._entry("Left Guest")
        self.client.post(
            reverse("webui:daybook_turn_action", args=[passed.pk]),
            {"action": "pass"})
        self.client.post(
            reverse("webui:daybook_turn_action", args=[left.pk]),
            {"action": "left"})
        passed.refresh_from_db()
        left.refresh_from_db()
        self.assertEqual(passed.status, TurnEntry.Status.PASSED)
        self.assertEqual(left.status, TurnEntry.Status.LEFT)

    def test_done_from_in_service(self):
        entry = self._entry("Seated Guest",
                            status=TurnEntry.Status.IN_SERVICE,
                            assigned_staff=self.staff)
        self.client.post(
            reverse("webui:daybook_turn_action", args=[entry.pk]),
            {"action": "done"})
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.DONE)

    def test_action_not_offered_for_status_is_ignored(self):
        entry = self._entry("Done Guest", status=TurnEntry.Status.DONE,
                            assigned_staff=self.staff)
        self.client.post(
            reverse("webui:daybook_turn_action", args=[entry.pk]),
            {"action": "seat"})
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.DONE)
        self.assertIsNone(entry.seated_at)

    def test_action_on_another_salons_entry_is_404(self):
        other = Salon.objects.create(name="Other", timezone="UTC")
        entry = self._entry("Elsewhere", salon=other)
        resp = self.client.post(
            reverse("webui:daybook_turn_action", args=[entry.pk]),
            {"action": "left"})
        self.assertEqual(resp.status_code, 404)
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.WAITING)

    # --- FT-5: book (turn -> appointment) ----------------------------

    def test_board_offers_book_for_waiting_and_called(self):
        self._entry("Waiting Guest")
        self._entry("Called Guest", status=TurnEntry.Status.CALLED,
                    assigned_staff=self.staff)
        resp = self._board()
        self.assertContains(resp, 'value="book"')
        self.assertContains(resp, ">Book</button>")

    def test_book_action_converts_the_turn(self):
        entry = self._entry("Waiting Guest", service=self.service,
                            assigned_staff=self.staff)
        resp = self.client.post(
            reverse("webui:daybook_turn_action", args=[entry.pk]),
            {"action": "book"})
        self.assertEqual(resp.status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.IN_SERVICE)
        self.assertIsNotNone(entry.appointment)
        appt = entry.appointment
        self.assertEqual(appt.staff_member, self.staff)
        self.assertEqual(appt.service, self.service)
        self.assertEqual(appt.status, Appointment.Status.BOOKED)
        self.assertEqual(appt.origin, Appointment.Origin.WALK_IN)
        self.assertEqual(
            appt.end - appt.start, datetime.timedelta(minutes=45))

    def test_book_action_without_stylist_leaves_entry_waiting(self):
        entry = self._entry("Waiting Guest", service=self.service)
        resp = self.client.post(
            reverse("webui:daybook_turn_action", args=[entry.pk]),
            {"action": "book"})
        self.assertEqual(resp.status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.WAITING)
        self.assertIsNone(entry.appointment)
        self.assertEqual(Appointment.objects.count(), 0)

    def test_book_action_on_another_salons_entry_is_404(self):
        other = Salon.objects.create(name="Other", timezone="UTC")
        entry = self._entry("Elsewhere", salon=other, service=self.service,
                            assigned_staff=self.staff)
        resp = self.client.post(
            reverse("webui:daybook_turn_action", args=[entry.pk]),
            {"action": "book"})
        self.assertEqual(resp.status_code, 404)
        entry.refresh_from_db()
        self.assertEqual(entry.status, TurnEntry.Status.WAITING)
        self.assertEqual(Appointment.objects.count(), 0)
