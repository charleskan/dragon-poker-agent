import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('portal', '0007_realtime'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='PoolCredential',
            fields=[
                ('tenant', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, primary_key=True, serialize=False, to='portal.tenant')),
                ('account_tag', models.CharField(max_length=64, unique=True)),
                ('sealed', models.BinaryField()),
            ],
        ),
        migrations.CreateModel(
            name='PoolSlot',
            fields=[
                ('id', models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ('approved_until', models.DateTimeField()),
                ('days', models.PositiveSmallIntegerField()),
                ('sku', models.PositiveIntegerField()),
                ('price', models.PositiveIntegerField()),
                ('template', models.CharField(max_length=64)),
                ('state', models.CharField(default='approved', max_length=16)),
                ('device', models.CharField(max_length=100, null=True, unique=True)),
                ('expires', models.DateTimeField(null=True)),
                ('receipt', models.JSONField(default=dict)),
                ('updated', models.DateTimeField(auto_now=True)),
                ('job', models.OneToOneField(null=True, on_delete=django.db.models.deletion.PROTECT, to='portal.job')),
                ('owner', models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name='private_slots', to=settings.AUTH_USER_MODEL)),
                ('sponsor', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
                ('tenant', models.OneToOneField(null=True, on_delete=django.db.models.deletion.PROTECT, to='portal.tenant')),
            ],
        ),
    ]
