from datetime import datetime, timezone

from django.contrib.auth import get_user_model
from django.urls import reverse

from bookings.models import Appointment, AppointmentNote
from webui.tests import WebuiTestBase


class ModificationsTests(WebuiTestBase):
    def setUp(self):
        super().setUp()
        self.actor = get_user_model().objects.create_superuser("desk", password="test")
        self.client.force_login(self.actor)
        self.appt = Appointment.objects.create(client=self.person, service=self.service,
            staff_member=self.member, start=datetime(2026, 11, 2, 15, tzinfo=timezone.utc),
            end=datetime(2026, 11, 2, 16, tzinfo=timezone.utc))
        self.url = reverse("webui:appointment_modifications")
        self.params = {"id": self.appt.pk}

    def details(self):
        response = self.client.get(self.url, self.params)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_move_preserves_links_and_rejects_stale_confirmation(self):
        before = self.details()
        note = AppointmentNote.objects.create(appointment=self.appt, body="Formula")
        data = dict(before, action="move", date="2026-11-10", time="11:00", minutes=15)
        payload = {key: data[key] for key in ("id", "version", "action", "date", "time", "minutes", "staff")}
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.details()["date"], "2026-11-10")
        self.assertEqual(self.details()["minutes"], 60)
        self.assertEqual(note.appointment_id, self.appt.pk)
        self.assertEqual(self.client.post(self.url, payload).status_code, 409)
        self.assertEqual(Appointment.objects.count(), 1)

    def test_conflicting_edit_and_explicit_cancellation(self):
        data = self.details()
        self.appt.pk = None
        self.appt.external_id = ""
        self.appt.save()
        params = {key: data[key] for key in ("id", "version", "date", "time", "minutes", "staff", "service")}
        overlap = dict(params, time=data["time"][:3] + "05", action="edit")
        self.assertTrue(self.client.post(self.url, overlap).json()["overlap"])
        self.assertEqual(self.client.post(self.url, dict(overlap, allow_overlap="1")).status_code, 200)
        params["version"] = self.details()["version"]
        params.update(time="12:00", minutes=30, action="edit")
        response = self.client.post(self.url, params)
        self.assertEqual(response.status_code, 200, response.content)
        data = self.details()
        self.assertEqual(data["minutes"], 30)
        response = self.client.post(self.url, dict(self.params, action="cancel", version=data["version"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Appointment.objects.get(pk=data["id"]).status, "cancelled")

    def test_permissions_and_collapsed_panels(self):
        page = self.client.get(reverse("webui:daybook"), {"date":"2026-11-02"})
        self.assertContains(page, 'id="modify-dialog"')
        self.assertContains(page, '<details name="desk-panels"><summary>Snapshots')
        self.assertContains(page, '<details name="desk-panels"><summary>Waitlist')
        self.assertContains(page, 'data-can-edit="1"')
        self.client.logout()
        desk = self.client.get(reverse("webui:daybook"), {"date": "2026-11-02"})
        self.assertContains(desk, 'id="modify-dialog"')
        self.assertContains(desk, 'data-can-edit="0"')
        self.assertContains(desk, 'modifications.js')
        self.assertContains(desk, 'id="modify-login"')
        self.assertContains(desk, "rail-modify")
        self.assertEqual(self.client.get(self.url, self.params).status_code, 403)
        self.assertEqual(self.client.post(self.url, dict(self.params, action="cancel")).status_code, 403)
