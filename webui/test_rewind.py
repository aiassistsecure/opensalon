"""RW-1 Rewind: as-of day book (read-only) + restore-confirm stub."""
import datetime

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment, RewindRestoreRequest
from bookings.rewind import rewind_view
from webui.tests import WebuiTestBase

DAY = datetime.date(2026, 11, 2)  # a Monday
AS_OF = timezone.make_aware(datetime.datetime(2026, 11, 1, 12, 0))


def _appt(person, member, service, hour=10, status="booked"):
    return Appointment.objects.create(
        client=person, staff_member=member, service=service,
        start=timezone.make_aware(datetime.datetime(2026, 11, 2, hour, 0)),
        end=timezone.make_aware(datetime.datetime(2026, 11, 2, hour + 1, 0)),
        status=status,
    )


def _stamp(appt, created, updated):
    Appointment.objects.filter(pk=appt.pk).update(
        created_at=created, updated_at=updated
    )
    appt.refresh_from_db()


class RewindServiceTests(WebuiTestBase):
    def test_only_appointments_recorded_by_as_of_appear(self):
        early = _appt(self.person, self.member, self.service, hour=10)
        _stamp(early, AS_OF - datetime.timedelta(days=1), AS_OF - datetime.timedelta(days=1))
        late = _appt(self.person, self.member, self.service, hour=12)
        _stamp(late, AS_OF + datetime.timedelta(hours=1), AS_OF + datetime.timedelta(hours=1))
        view = rewind_view(self.salon, DAY, AS_OF)
        ids = [e.appointment_id for e in view.entries]
        self.assertEqual(ids, [early.pk])

    def test_changed_since_flagged_from_updated_at(self):
        appt = _appt(self.person, self.member, self.service)
        _stamp(appt, AS_OF - datetime.timedelta(days=2), AS_OF + datetime.timedelta(hours=3))
        view = rewind_view(self.salon, DAY, AS_OF)
        self.assertEqual(view.changed_count, 1)
        self.assertTrue(view.entries[0].changed_since)
        self.assertIn("cannot be reconstructed", view.limitation)


class RewindPageTests(WebuiTestBase):
    def setUp(self):
        super().setUp()
        self.appt = _appt(self.person, self.member, self.service)
        _stamp(self.appt, AS_OF - datetime.timedelta(days=1), AS_OF - datetime.timedelta(days=1))

    def test_past_day_renders_read_only(self):
        response = self.client.get(reverse("webui:rewind"), {
            "date": "2026-11-02", "as_of": "2026-11-01T12:00",
        })
        self.assertContains(response, "Jaime Orta")
        self.assertContains(response, "Read-only view")
        self.assertContains(response, "cannot be reconstructed")

    def test_appointment_recorded_after_as_of_is_hidden(self):
        late = _appt(self.person, self.member, self.service, hour=14)
        _stamp(late, AS_OF + datetime.timedelta(days=1), AS_OF + datetime.timedelta(days=1))
        response = self.client.get(reverse("webui:rewind"), {
            "date": "2026-11-02", "as_of": "2026-11-01T12:00",
        })
        html = response.content.decode()
        self.assertEqual(html.count("Jaime Orta"), 1)


class RestoreStubTests(WebuiTestBase):
    def setUp(self):
        super().setUp()
        self.appt = _appt(self.person, self.member, self.service)

    def _post(self, **data):
        payload = {"date": "2026-11-02", "as_of": "2026-11-01T12:00"}
        payload.update(data)
        return self.client.post(reverse("webui:rewind_restore_confirm"), payload)

    def test_without_confirmation_nothing_is_recorded(self):
        response = self._post()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(RewindRestoreRequest.objects.count(), 0)

    def test_confirm_records_intent_and_changes_nothing(self):
        before = (self.appt.status, self.appt.start, self.appt.end)
        response = self._post(confirm="yes")
        self.assertContains(response, "No restore was performed")
        self.assertEqual(RewindRestoreRequest.objects.count(), 1)
        self.appt.refresh_from_db()
        self.assertEqual((self.appt.status, self.appt.start, self.appt.end), before)

    def test_present_day_book_unaffected(self):
        self._post(confirm="yes")
        response = self.client.get(reverse("webui:daybook"), {"date": "2026-11-02"})
        self.assertContains(response, "Jaime Orta")
