from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0022_mcp_test_grant"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="mcptestgrant",
            name="max_rounds",
        ),
    ]
