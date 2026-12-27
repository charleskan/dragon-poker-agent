from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0020_retire_live_preview"),
    ]

    operations = [
        migrations.AddField(
            model_name="knowledge",
            name="variation",
            field=models.BinaryField(null=True),
        ),
    ]
