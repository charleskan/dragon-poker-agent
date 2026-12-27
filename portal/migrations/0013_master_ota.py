from django.db import migrations, models


def watch_updates(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("""
            CREATE FUNCTION drapo_ota_notice() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF OLD.update_required IS DISTINCT FROM NEW.update_required THEN
                    PERFORM pg_notify('drapo_v1', 'ota');
                END IF;
                RETURN NULL;
            END;
            $$;
            CREATE TRIGGER drapo_ota_notice AFTER INSERT OR DELETE OR UPDATE OF update_required
            ON portal_masterimage FOR EACH ROW EXECUTE FUNCTION drapo_ota_notice();
        """)


def unwatch_updates(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("DROP TRIGGER drapo_ota_notice ON portal_masterimage")
        schema_editor.execute("DROP FUNCTION drapo_ota_notice()")


def preserve_legacy_cleanup(apps, schema_editor):
    images = apps.get_model("portal", "MasterImage").objects.using(schema_editor.connection.alias)
    images.filter(state__in=("queued", "running", "cleanup_pending"), pending={}).exclude(
        previous={}).update(cleanup={"legacy": True})


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0012_screenincident"),
    ]

    operations = [
        migrations.AddField(
            model_name="masterimage",
            name="blocked_version",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="masterimage",
            name="cleanup",
            field=models.JSONField(default=dict),
        ),
        migrations.AddField(
            model_name="masterimage",
            name="update_required",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(watch_updates, unwatch_updates),
        migrations.RunPython(preserve_legacy_cleanup, migrations.RunPython.noop),
    ]
