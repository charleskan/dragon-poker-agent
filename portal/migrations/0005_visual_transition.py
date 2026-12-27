import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('portal', '0004_cloud_queue'),
    ]

    operations = [
        migrations.CreateModel(
            name='VisualTransition',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('scope', models.CharField(max_length=64)),
                ('cue', models.CharField(max_length=24)),
                ('action', models.CharField(max_length=24)),
                ('successor', models.CharField(max_length=24)),
                ('vector', models.BinaryField()),
                ('verified', models.DateTimeField(auto_now=True)),
                ('tenant', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='transitions', to='portal.tenant')),
            ],
            options={
                'indexes': [models.Index(fields=['tenant', '-verified'], name='portal_visu_tenant__56ff9c_idx')],
                'constraints': [models.UniqueConstraint(fields=('tenant', 'scope', 'cue', 'action', 'successor'), name='unique_visual_transition')],
            },
        ),
    ]
