from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("bookings", "0015_merge_20261201_0240"),
        ("saloncore", "0010_service_apply_minutes_serviceprice_apply_minutes_and_more"),
    ]

    operations = [
        migrations.CreateModel(
            name="RewindRestoreRequest",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("day", models.DateField()),
                ("as_of", models.DateTimeField()),
                ("requested_at", models.DateTimeField(auto_now_add=True)),
                ("salon", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="rewind_restore_requests", to="saloncore.salon")),
            ],
            options={"ordering": ["-requested_at"]},
        ),
    ]
