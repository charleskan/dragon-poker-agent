from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0002_provider_and_activity_scan"),
    ]

    operations = [
        migrations.AddField(
            model_name="tenant",
            name="handover",
            field=models.JSONField(default=dict),
        ),
    ]
