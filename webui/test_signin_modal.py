"""Modal sign-in: PIN only, in place (founder, 2026-11-30).

The sidebar's Stylist sign-in used to be a full-page chain —
page, sign-in page, redirect, My day — that looped the desk in
circles. The modal door replaces it in-app: the salon is implied
by the desk, the time-clock PIN is unique on the team, so the
PIN alone names the account through the clock's own resolution.
These tests pin the door: a valid PIN establishes the very
session the sign-in page establishes, the answer is JSON (never
a redirect, so no chain can form), and a wrong PIN answers with
an error and no session.
"""

import json

from django.test import TestCase
from django.urls import reverse

from saloncore.models import Salon
from team.models import StaffMember


class SignInPinTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Modal Salon", timezone="UTC")
        self.member = StaffMember.objects.create(
            salon=self.salon, display_name="Dana",
            email="dana@salon.test", pin="2468",
        )
        self.url = reverse("webui:sign_in_pin")

    def _post(self, payload):
        return self.client.post(
            self.url, data=json.dumps(payload), content_type="application/json"
        )

    def test_pin_alone_signs_in(self):
        response = self._post({"pin": "2468"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(response.json()["member"], "Dana")
        self.assertEqual(
            self.client.session.get("staff_member_id"), self.member.pk
        )

    def test_no_redirect_cycle(self):
        """The modal answer is a 200, not a redirect — and every
        page the desk touches next answers 200 first try, signed
        in, with no redirect chain anywhere."""
        response = self._post({"pin": "2468"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.has_header("Location"))
        for name in ("webui:daybook", "webui:my_day"):
            page = self.client.get(reverse(name), follow=True)
            self.assertEqual(page.status_code, 200)
            self.assertEqual(page.redirect_chain, [])
        # The refreshed page names the member: the account card
        # the modal flow refreshes in place.
        page = self.client.get(reverse("webui:daybook"))
        self.assertContains(page, "Dana")
        self.assertContains(page, "Sign out")

    def test_wrong_pin_answers_error_and_no_session(self):
        response = self._post({"pin": "9999"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["ok"])
        self.assertIn("doesn't match", response.json()["error"])
        self.assertIsNone(self.client.session.get("staff_member_id"))

    def test_blank_pin_never_matches(self):
        StaffMember.objects.create(
            salon=self.salon, display_name="NoPin", email="", pin=""
        )
        response = self._post({"pin": ""})
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.client.session.get("staff_member_id"))

    def test_inactive_member_stays_out(self):
        StaffMember.objects.create(
            salon=self.salon, display_name="Gone", pin="1357", active=False
        )
        response = self._post({"pin": "1357"})
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.client.session.get("staff_member_id"))

    def test_pin_resolves_in_own_salon_only(self):
        """The clock's fence holds: a PIN from another salon's
        team does not name an account at this desk."""
        other = Salon.objects.create(name="Other Salon", timezone="UTC")
        StaffMember.objects.create(
            salon=other, display_name="Otto", pin="7777"
        )
        # The desk's salon is the first salon; Otto's PIN belongs
        # to the second salon's team and must not resolve — until
        # it is this desk's only salon asking, which it is not.
        response = self._post({"pin": "7777"})
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.client.session.get("staff_member_id"))

    def test_bad_payload_is_a_clean_no(self):
        response = self.client.post(
            self.url, data="not json", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.client.session.get("staff_member_id"))

    def test_modal_markup_rides_the_shell(self):
        """Signed out, the page carries the trigger and the modal
        (PIN pad, no email field) with the endpoint wired."""
        page = self.client.get(reverse("webui:daybook"))
        self.assertContains(page, 'id="signInLink"')
        self.assertContains(page, 'id="signInModal"')
        self.assertContains(page, 'id="siPad"')
        self.assertContains(page, f'data-signin-url="{self.url}"')
        modal = page.content.decode().split('id="signInModal"', 1)[1]
        modal = modal.split('id="signInModal"', 1)[0].split(
            '<nav class="tabbar"', 1
        )[0]
        self.assertNotIn('name="email"', modal)
        self.assertNotIn('type="email"', modal)


class SignInPageUnchangedTests(TestCase):
    """The standalone page keeps its email + PIN door for direct
    visits; the modal is a second door onto the same session."""

    def setUp(self):
        self.salon = Salon.objects.create(name="Page Salon", timezone="UTC")
        self.member = StaffMember.objects.create(
            salon=self.salon, display_name="Dana",
            email="dana@salon.test", pin="2468",
        )

    def test_page_still_signs_in_and_redirects(self):
        response = self.client.post(
            reverse("webui:sign_in"),
            {"email": "dana@salon.test", "pin": "2468"},
        )
        self.assertRedirects(
            response, reverse("webui:my_day"), fetch_redirect_response=False
        )
        self.assertEqual(
            self.client.session.get("staff_member_id"), self.member.pk
        )

    def test_both_doors_establish_the_same_session(self):
        page_client = self.client
        page_client.post(
            reverse("webui:sign_in"),
            {"email": "dana@salon.test", "pin": "2468"},
        )
        from django.test import Client

        modal_client = Client()
        modal_client.post(
            reverse("webui:sign_in_pin"),
            data=json.dumps({"pin": "2468"}),
            content_type="application/json",
        )
        self.assertEqual(
            page_client.session.get("staff_member_id"),
            modal_client.session.get("staff_member_id"),
        )
