"""Retire the JPEG model while older Web and Worker revisions drain."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("portal", "0019_grounded_knowledge")]

    # Older revisions still read and write this table. Detach it from Job so
    # Django can delete jobs and flush managed tables without the old model.
    # Drop the table in a later deployment after the old revisions drain.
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
