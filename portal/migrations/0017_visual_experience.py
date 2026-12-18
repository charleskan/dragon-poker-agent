from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("portal", "0016_mcp_token"),
    ]

    operations = [
        migrations.AddField(
            model_name="visualtransition",
            name="game_version",
            field=models.CharField(db_default="", default="", max_length=64),
        ),
        migrations.AddField(
            model_name="visualtransition",
            name="success_count",
            field=models.PositiveIntegerField(db_default=1, default=1),
        ),
        migrations.AddField(
            model_name="visualtransition",
            name="failure_count",
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="visualtransition",
            name="consecutive_failures",
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="visualtransition",
            name="expires_at",
            field=models.DateTimeField(null=True),
        ),
    ]
