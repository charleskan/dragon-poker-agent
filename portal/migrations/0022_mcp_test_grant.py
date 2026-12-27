import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("portal", "0021_target_variation"),
    ]

    operations = [
        migrations.CreateModel(
            name="MCPTestGrant",
            fields=[
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        serialize=False,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "digest",
                    models.CharField(editable=False, max_length=64, unique=True),
                ),
                ("auth_hash", models.CharField(editable=False, max_length=64)),
                ("stage_ids", models.JSONField()),
                ("rounds", models.PositiveSmallIntegerField()),
                ("max_rounds", models.PositiveSmallIntegerField()),
                ("budget_micro_usd", models.PositiveBigIntegerField(null=True)),
                ("expires", models.DateTimeField()),
                ("job_ids", models.JSONField(default=list)),
                (
                    "tenant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="portal.tenant"
                    ),
                ),
            ],
        ),
    ]
