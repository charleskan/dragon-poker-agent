import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('portal', '0011_masterimage'),
    ]

    operations = [
        migrations.CreateModel(
            name='ScreenIncident',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('phase', models.SlugField(db_index=False, max_length=32)),
                ('created', models.DateTimeField(default=django.utils.timezone.now)),
                ('updated', models.DateTimeField(auto_now=True)),
                ('attempts', models.PositiveIntegerField(default=0)),
                ('decisions', models.JSONField(default=list)),
                ('screenshot', models.BinaryField(null=True)),
                ('job', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='screen_incidents', to='portal.job')),
            ],
            options={
                'ordering': ['-created', '-id'],
                'indexes': [models.Index(fields=['job', '-created'], name='incident_job_created'), models.Index(condition=models.Q(('screenshot__isnull', False)), fields=['created'], name='incident_image_age')],
            },
        ),
    ]
