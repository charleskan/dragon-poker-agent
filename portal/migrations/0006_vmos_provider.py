from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0005_visual_transition"),
    ]

    operations = [
        migrations.AddField(
            model_name="dispatch",
            name="vmos_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="dispatch",
            name="vmos_inventory",
            field=models.JSONField(null=True),
        ),
        migrations.AddField(
            model_name="dispatch",
            name="vmos_pending",
            field=models.BooleanField(default=False),
        ),
        migrations.AlterField(
            model_name="tenant",
            name="provider",
            field=models.CharField(
                choices=[("clousd", "Clousd"), ("vmos", "VMOSCloud"), ("adb", "ADB")],
                default="clousd",
                max_length=16,
            ),
        ),
    ]
