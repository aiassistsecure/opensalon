from django.test import TestCase
from django.urls import reverse

from bookings.models import TurnEntry
from onlinebooking.turn_join import TurnJoinError, join_turn_queue, queue_position
from saloncore.models import Salon, Service, ServiceCategory
from team.models import StaffMember


class TurnJoinBase(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Example Salon", timezone="UTC")
        self.other_salon = Salon.objects.create(name="Other Salon", timezone="UTC")
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Floor Stylist"
        )
        self.other_staff = StaffMember.objects.create(
            salon=self.other_salon, display_name="Elsewhere Stylist"
        )
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.service = Service.objects.create(
            category=category, name="Haircut", service_minutes=45
        )
        other_category = ServiceCategory.objects.create(
            salon=self.other_salon, name="Hair"
        )
        self.other_service = Service.objects.create(
            category=other_category, name="Other Cut", service_minutes=30
        )

    def _join(self, salon=None, **kw):
        kw.setdefault("guest_name", "Walk-In Guest")
        kw.setdefault("service", self.service)
        return join_turn_queue(salon or self.salon, **kw)


class JoinTurnQueueTests(TurnJoinBase):
    def test_join_creates_waiting_qr_entry(self):
        entry = self._join(phone="4075551234", requested_staff=self.staff)
        self.assertEqual(entry.salon, self.salon)
        self.assertEqual(entry.source, TurnEntry.Source.QR)
        self.assertEqual(entry.status, TurnEntry.Status.WAITING)
        self.assertEqual(entry.service, self.service)
        self.assertEqual(entry.requested_staff, self.staff)
        self.assertEqual(entry.phone, "4075551234")

    def test_phone_is_optional(self):
        entry = self._join()
        self.assertEqual(entry.phone, "")

    def test_blank_name_is_rejected_and_writes_nothing(self):
        with self.assertRaises(TurnJoinError):
            self._join(guest_name="  ")
        self.assertEqual(TurnEntry.objects.count(), 0)

    def test_bad_phone_is_rejected(self):
        with self.assertRaises(TurnJoinError):
            self._join(phone="call me maybe")
        self.assertEqual(TurnEntry.objects.count(), 0)

    def test_missing_service_is_rejected(self):
        with self.assertRaises(TurnJoinError):
            self._join(service=None)
        self.assertEqual(TurnEntry.objects.count(), 0)

    def test_other_salons_service_is_rejected(self):
        with self.assertRaises(TurnJoinError):
            self._join(service=self.other_service)
        self.assertEqual(TurnEntry.objects.count(), 0)

    def test_other_salons_stylist_is_rejected(self):
        with self.assertRaises(TurnJoinError):
            self._join(requested_staff=self.other_staff)
        self.assertEqual(TurnEntry.objects.count(), 0)

    def test_inactive_service_is_rejected(self):
        self.service.active = False
        self.service.save()
        with self.assertRaises(TurnJoinError):
            self._join()


class QueuePositionTests(TurnJoinBase):
    def test_position_counts_waiting_ahead_in_arrival_order(self):
        first = self._join(guest_name="First")
        second = self._join(guest_name="Second")
        third = self._join(guest_name="Third")
        self.assertEqual(queue_position(self.salon, first), 1)
        self.assertEqual(queue_position(self.salon, second), 2)
        self.assertEqual(queue_position(self.salon, third), 3)

    def test_called_entries_no_longer_count_ahead(self):
        first = self._join(guest_name="First")
        second = self._join(guest_name="Second")
        first.status = TurnEntry.Status.CALLED
        first.save()
        self.assertIsNone(queue_position(self.salon, first))
        self.assertEqual(queue_position(self.salon, second), 1)

    def test_position_is_none_for_another_salons_entry(self):
        entry = self._join()
        self.assertIsNone(queue_position(self.other_salon, entry))


class TurnJoinPageTests(TurnJoinBase):
    def test_page_renders_branded_with_salon_choices_only(self):
        response = self.client.get(reverse("webui:turn_join"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Example Salon")
        self.assertContains(response, "Haircut")
        self.assertContains(response, "Floor Stylist")
        self.assertNotContains(response, "Other Cut")
        self.assertNotContains(response, "Elsewhere Stylist")

    def test_post_joins_and_confirmation_shows_position(self):
        self._join(guest_name="Ahead Guest")
        response = self.client.post(reverse("webui:turn_join"), {
            "guest_name": "Page Guest",
            "phone": "",
            "service": str(self.service.pk),
            "requested_staff": str(self.staff.pk),
        })
        self.assertRedirects(response, reverse("webui:turn_join_done"))
        entry = TurnEntry.objects.get(guest_name="Page Guest")
        self.assertEqual(entry.source, TurnEntry.Source.QR)
        self.assertEqual(entry.salon, self.salon)
        done = self.client.get(reverse("webui:turn_join_done"))
        self.assertContains(done, "number 2 in the queue")

    def test_post_with_other_salons_service_creates_nothing(self):
        response = self.client.post(reverse("webui:turn_join"), {
            "guest_name": "Sneaky Guest",
            "phone": "",
            "service": str(self.other_service.pk),
            "requested_staff": "",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(TurnEntry.objects.count(), 0)

    def test_post_with_other_salons_stylist_creates_nothing(self):
        response = self.client.post(reverse("webui:turn_join"), {
            "guest_name": "Sneaky Guest",
            "phone": "",
            "service": str(self.service.pk),
            "requested_staff": str(self.other_staff.pk),
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(TurnEntry.objects.count(), 0)

    def test_confirmation_without_a_join_redirects_to_form(self):
        response = self.client.get(reverse("webui:turn_join_done"))
        self.assertRedirects(response, reverse("webui:turn_join"))
