import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0018_stage_knowledge"),
    ]

    operations = [
        migrations.CreateModel(
            name="Knowledge",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("subject", models.CharField(blank=True, max_length=80)),
                ("relation", models.CharField(blank=True, max_length=80)),
                ("object", models.CharField(blank=True, max_length=80)),
                ("target", models.CharField(blank=True, max_length=80)),
                ("bound", models.CharField(blank=True, max_length=64)),
                ("example", models.CharField(blank=True, max_length=64)),
                ("template", models.BinaryField(default=bytes)),
                ("offset", models.JSONField(default=list)),
                ("duration_ms", models.PositiveIntegerField(default=0)),
                (
                    "transition",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge",
                        to="portal.visualtransition",
                    ),
                ),
            ],
        ),
    ]
