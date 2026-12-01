from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("saloncore", "0011_resource_serviceresourcerequirement_and_more")]
    operations = [
        migrations.AddField(
            model_name="service",
            name="requires_patch_test",
            field=models.BooleanField(default=False),
        ),
    ]
