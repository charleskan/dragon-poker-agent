from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0023_remove_mcp_test_round_limit"),
    ]

    operations = [
        migrations.AddField(
            model_name="mcptestgrant",
            name="pool_grant",
            field=models.CharField(editable=False, max_length=32, null=True),
        ),
    ]
