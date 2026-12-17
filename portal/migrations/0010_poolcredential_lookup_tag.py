from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("portal", "0009_player_accounts"),
    ]

    operations = [
        migrations.AddField(
            model_name="poolcredential",
            name="lookup_tag",
            field=models.CharField(editable=False, max_length=64, null=True, unique=True),
        ),
    ]
