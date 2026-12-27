from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("portal", "0024_test_dispatch_consent")]
    operations = [
        migrations.AlterField(model_name="mcptestgrant", name="expires", field=models.DateTimeField(null=True)),
        *[migrations.AddField(model_name="mcptestgrant", name=name,
                              field=models.BooleanField(default=False, db_default=False))
          for name in ("all_stages", "scan_events", "sync_role")],
    ]
