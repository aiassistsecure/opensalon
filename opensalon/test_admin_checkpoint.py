from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse

from opensalon.backends.nedb.embedded import EmbeddedConnection


class ClosingCheckpointAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.superuser = users.create_superuser(username="owner")
        cls.staff = users.create_user(username="desk", is_staff=True)
        cls.non_staff = users.create_user(username="guest")

    def setUp(self):
        self.index = reverse("admin:index")
        self.action = reverse("admin:closing_checkpoint")
        self.queue = Mock(return_value=True)
        self.native_connection = SimpleNamespace(
            ensure_connection=Mock(),
            connection=SimpleNamespace(request_hydration_checkpoint=self.queue)
        )

    def test_superuser_can_queue_with_valid_post_and_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.superuser)
        with patch("opensalon.admin.connection", self.native_connection):
            self.assertEqual(client.post(self.action).status_code, 403)
            self.assertContains(client.get(self.index), "Write closing checkpoint")
            self.assertEqual(client.get(self.action).status_code, 405)
            self.queue.assert_not_called()

            csrf = client.cookies["csrftoken"].value
            response = client.post(self.action, {"csrfmiddlewaretoken": csrf}, follow=True)
        self.assertRedirects(response, self.index)
        self.assertContains(response, "Closing checkpoint queued.")
        self.queue.assert_called_once_with()

    def test_staff_without_superuser_cannot_use_action(self):
        self.client.force_login(self.staff)
        self.assertNotContains(self.client.get(self.index), "Write closing checkpoint")
        with patch("opensalon.admin.connection", self.native_connection):
            self.assertEqual(self.client.post(self.action).status_code, 403)
        self.queue.assert_not_called()

    def test_non_staff_and_anonymous_are_sent_to_admin_login(self):
        with patch("opensalon.admin.connection", self.native_connection):
            login = f"{reverse('admin:login')}?next={self.action}"
            self.assertRedirects(
                self.client.post(self.action), login, fetch_redirect_response=False,
            )
            self.client.force_login(self.non_staff)
            self.assertRedirects(
                self.client.post(self.action), login, fetch_redirect_response=False,
            )
        self.queue.assert_not_called()

    def test_missing_native_capability_reports_unavailable(self):
        self.client.force_login(self.superuser)
        database = SimpleNamespace(ensure_connection=Mock(), connection=object())
        with patch("opensalon.admin.connection", database):
            response = self.client.post(self.action, follow=True)
        self.assertContains(response, "Closing checkpoint unavailable.")

    def test_inactive_native_hydration_reports_unavailable(self):
        self.client.force_login(self.superuser)
        self.queue.return_value = False
        with patch("opensalon.admin.connection", self.native_connection):
            response = self.client.post(self.action, follow=True)
        self.assertContains(response, "Closing checkpoint unavailable.")
        self.queue.assert_called_once_with()


class EmbeddedCheckpointCapabilityTests(SimpleTestCase):
    def test_queue_targets_existing_embedded_core(self):
        queue = Mock(return_value=True)
        runtime = SimpleNamespace(request_hydration_checkpoint=queue)
        connection = EmbeddedConnection("default", {})
        with patch("opensalon.backends.nedb.embedded._CORES", {"default": runtime}):
            self.assertTrue(connection.request_hydration_checkpoint())
        queue.assert_called_once_with()

    def test_unsupported_wheel_does_not_open_another_store(self):
        connection = EmbeddedConnection("default", {})
        with (
            patch("opensalon.backends.nedb.embedded._CORES", {"default": object()}),
            patch("opensalon.backends.nedb.embedded.core_for") as core_for,
        ):
            self.assertFalse(connection.request_hydration_checkpoint())
        core_for.assert_not_called()
