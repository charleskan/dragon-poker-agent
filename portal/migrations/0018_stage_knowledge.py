from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('portal', '0017_visual_experience'),
    ]

    operations = [
        migrations.CreateModel(
            name='StageKnowledge',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('game_version', models.CharField(max_length=64)),
                ('stage', models.CharField(max_length=64)),
                ('stp', models.PositiveSmallIntegerField(null=True)),
                ('pending_stp', models.PositiveSmallIntegerField(null=True)),
                ('expires_at', models.DateTimeField(null=True)),
                ('updated', models.DateTimeField(auto_now=True)),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('game_version', 'stage'), name='unique_stage_build')],
            },
        ),
    ]
