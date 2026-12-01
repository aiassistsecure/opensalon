from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('bookings', '0011_appointment_deposit_due_amount_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='appointment',
            name='corrective_of',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='corrective_appointments', to='bookings.appointment'),
        ),
        migrations.AddField(
            model_name='appointment',
            name='recovery_promise',
            field=models.TextField(blank=True, default=''),
        ),
    ]
