from django.contrib import admin

from webui.models import SyncStatus


@admin.register(SyncStatus)
class SyncStatusAdmin(admin.ModelAdmin):
    list_display = ("salon", "last_snapshot_at", "snapshot_seq",
                    "door_open", "door_reason", "updated_at")
    list_filter = ("door_open",)
    search_fields = ("salon__name", "door_reason")
