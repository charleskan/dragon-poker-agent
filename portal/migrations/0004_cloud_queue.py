import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('portal', '0003_provider_handover'),
    ]

    operations = [
        migrations.CreateModel(
            name='Dispatch',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('execution', models.CharField(blank=True, max_length=128)),
                ('updated', models.DateTimeField(default=django.utils.timezone.now)),
                ('inventory_pending', models.BooleanField(default=False)),
                ('inventory_at', models.DateTimeField(null=True)),
                ('inventory', models.JSONField(default=list, null=True)),
            ],
        ),
        migrations.AddField(
            model_name='job',
            name='command',
            field=models.CharField(blank=True, max_length=12),
        ),
        migrations.AddField(
            model_name='job',
            name='execution',
            field=models.CharField(blank=True, max_length=128),
        ),
        migrations.AddField(
            model_name='job',
            name='options',
            field=models.JSONField(default=dict),
        ),
    ]
