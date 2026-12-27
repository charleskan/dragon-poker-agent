from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("portal", "0019_grounded_knowledge")]

    operations = [
        migrations.AlterField(
            model_name="livepreview",
            name="job",
            field=models.OneToOneField(
                "portal.job", primary_key=True, serialize=False, on_delete=models.CASCADE,
                db_constraint=False,
            ),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.DeleteModel(name="LivePreview")],
        ),
    ]
