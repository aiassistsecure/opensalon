from django.contrib import messages
from django.contrib.admin import AdminSite
from django.contrib.admin.apps import AdminConfig
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.shortcuts import redirect
from django.urls import path, reverse
from django.views.decorators.http import require_POST


class OpenSalonAdminSite(AdminSite):
    index_template = "admin/opensalon_index.html"

    def get_urls(self):
        return [
            path(
                "closing-checkpoint/",
                self.admin_view(require_POST(self.request_closing_checkpoint)),
                name="closing_checkpoint",
            ),
        ] + super().get_urls()

    def request_closing_checkpoint(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied

        # Only the embedded adapter exposes the native queueing capability.
        # This request shares the process and connection with the Daybook.
        connection.ensure_connection()
        queue = getattr(connection.connection, "request_hydration_checkpoint", None)
        if queue is not None and queue():
            messages.success(
                request, "Closing checkpoint queued. NEDB will write it in the background.",
            )
        else:
            messages.warning(
                request,
                "Closing checkpoint unavailable. It requires a compatible embedded "
                "NEDB build with live hydration enabled.",
            )
        return redirect(reverse("admin:index", current_app=self.name))


class OpenSalonAdminConfig(AdminConfig):
    default_site = "opensalon.admin.OpenSalonAdminSite"
