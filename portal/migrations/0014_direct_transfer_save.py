from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0013_master_ota"),
    ]

    operations = [
        migrations.AddField(
            model_name="poolcredential",
            name="grant",
            field=models.CharField(editable=False, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name="poolcredential",
            name="transfer_code",
            field=models.CharField(editable=False, max_length=96, null=True),
        ),
        migrations.AddField(
            model_name="poolcredential",
            name="transfer_password",
            field=models.CharField(editable=False, max_length=96, null=True),
        ),
        migrations.AlterField(
            model_name="poolcredential",
            name="account_tag",
            field=models.CharField(
                editable=False, max_length=64, null=True, unique=True
            ),
        ),
        migrations.AlterField(
            model_name="poolcredential",
            name="sealed",
            field=models.BinaryField(null=True),
        ),
        migrations.AddConstraint(
            model_name="poolcredential",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("account_tag__isnull", False),
                        ("grant__isnull", True),
                        ("sealed__isnull", False),
                        ("transfer_code__isnull", True),
                        ("transfer_password__isnull", True),
                    ),
                    models.Q(
                        ("account_tag__isnull", True),
                        ("grant__isnull", False),
                        ("lookup_tag__isnull", False),
                        ("sealed__isnull", True),
                        ("transfer_code__isnull", False),
                        ("transfer_password__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="pool_credential_storage",
            ),
        ),
    ]
