import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('portal', '0010_poolcredential_lookup_tag'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='MasterImage',
            fields=[
                ('id', models.PositiveSmallIntegerField(default=1, primary_key=True, serialize=False)),
                ('state', models.CharField(default='idle', max_length=24)),
                ('step', models.CharField(default='', max_length=32)),
                ('revision', models.PositiveIntegerField(default=0)),
                ('execution', models.CharField(blank=True, max_length=128)),
                ('current', models.JSONField(default=dict)),
                ('previous', models.JSONField(default=dict)),
                ('pending', models.JSONField(default=dict)),
                ('updated', models.DateTimeField(auto_now=True)),
                ('actor', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'constraints': [models.CheckConstraint(condition=models.Q(('id', 1)), name='master_image_singleton')],
            },
        ),
    ]
