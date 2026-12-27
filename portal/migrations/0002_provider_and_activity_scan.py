import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="tenant",
            name="activities",
            field=models.JSONField(default=dict),
        ),
        migrations.AddField(
            model_name="tenant",
            name="enrollee",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="pending_phones",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="tenant",
            name="provider",
            field=models.CharField(
                choices=[("clousd", "Clousd"), ("adb", "ADB")],
                default="clousd",
                max_length=16,
            ),
        ),
    ]
