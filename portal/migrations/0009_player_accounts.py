import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def expire_unused(apps, schema_editor):
    apps.get_model("portal", "PoolSlot").objects.filter(state="approved", device=None, job=None).update(state="cancelled")


class Migration(migrations.Migration):

    dependencies = [
        ('portal', '0008_task_pool'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(expire_unused, migrations.RunPython.noop),
        migrations.AddField(
            model_name='tenant',
            name='alias',
            field=models.CharField(blank=True, max_length=48, null=True),
        ),
        migrations.AddField(
            model_name='tenant',
            name='owner',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='game_accounts', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AlterField(
            model_name='poolslot',
            name='approved_until',
            field=models.DateTimeField(null=True),
        ),
        migrations.AlterField(
            model_name='poolslot',
            name='state',
            field=models.CharField(default='busy', max_length=16),
        ),
    ]
