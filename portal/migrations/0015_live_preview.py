import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0014_direct_transfer_save"),
    ]

    operations = [
        migrations.CreateModel(
            name="LivePreview",
            fields=[
                (
                    "job",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        serialize=False,
                        to="portal.job",
                    ),
                ),
                ("scope", models.CharField(max_length=64)),
                ("since", models.DateTimeField(default=django.utils.timezone.now)),
                ("until", models.DateTimeField()),
                ("captured_at", models.DateTimeField(null=True)),
                ("jpeg", models.BinaryField(null=True)),
            ],
        ),
    ]
