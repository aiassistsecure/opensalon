from datetime import datetime, timedelta, timezone

from bookings.models import Appointment
from clients.models import Client
from team.models import StaffMember, StaffNotification
from webui.tests import WebuiTestBase


class GuestCheckInTests(WebuiTestBase):
    def test_home_and_daybook_check_in_same_guest_for_local_day(self):
        self.salon.timezone = "America/New_York"
        self.salon.save()
        second = StaffMember.objects.create(salon=self.salon, display_name="Second stylist")
        lookalike = Client.objects.create(salon=self.salon, first_name=self.person.first_name,
                                          last_name=self.person.last_name)
        start = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)

        def book(hours, status="booked", member=None, guest=None):
            when = start + timedelta(hours=hours)
            return Appointment.objects.create(client=guest or self.person, staff_member=member or self.member,
                                              start=when, end=when + timedelta(minutes=30), status=status)

        anchor = book(0)
        sibling = book(12, "confirmed", second)  # 10 PM local, next UTC day.
        excluded = [book(14), book(-11), book(2, guest=lookalike)]
        excluded.extend(book(3, status) for status in ("completed", "in_service", "no_show", "cancelled"))
        data = {"appointment_id": anchor.pk, "status": "arrived"}
        response = self.client.post("/daybook/status/", data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        for row in (anchor, sibling):
            row.refresh_from_db()
            self.assertEqual(row.status, "arrived")
        for row in excluded:
            expected = row.status
            row.refresh_from_db()
            self.assertEqual(row.status, expected)

        # Retry through the journal, then check in another eligible sibling through it.
        op = {"kind": "status", "id": anchor.pk, "status": "arrived"}
        later = book(4, member=second)
        for _ in range(2):
            response = self.client.post("/daybook/apply/", {"ops": [op]}, content_type="application/json")
            self.assertTrue(response.json()["results"][0]["ok"])
        later.refresh_from_db()
        self.assertEqual(later.status, "arrived")
        self.assertCountEqual(StaffNotification.objects.values_list("appointment_id", "staff_member_id"),
                              [(anchor.pk, self.member.pk), (sibling.pk, second.pk), (later.pk, second.pk)])
