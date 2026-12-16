"""Commit-time invalidations for web processes listening to worker writes."""

from django.db import migrations


# Keep the protocol tiny. Multiple changes with the same payload in one
# transaction produce a single notification. No job data leaves the table.
FUNCTION = """
CREATE FUNCTION drapo_notice_v1() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    topic text;
BEGIN
    IF TG_TABLE_NAME = 'portal_job' THEN
        topic := 't:' || CASE WHEN TG_OP = 'DELETE' THEN OLD.tenant_id ELSE NEW.tenant_id END::text;
        IF TG_OP = 'UPDATE' AND OLD.tenant_id IS DISTINCT FROM NEW.tenant_id THEN
            PERFORM pg_notify('drapo_v1', 't:' || OLD.tenant_id::text);
        END IF;
    ELSIF TG_TABLE_NAME = 'portal_tenant' THEN
        topic := 't:' || CASE WHEN TG_OP = 'DELETE' THEN OLD.id ELSE NEW.id END::text;
        IF TG_OP = 'INSERT' THEN
            PERFORM pg_notify('drapo_v1', 'admin');
        ELSIF TG_OP = 'UPDATE' AND OLD.enabled IS DISTINCT FROM NEW.enabled THEN
            -- A re-enabled tenant was absent from the previous visibility set.
            PERFORM pg_notify('drapo_v1', 'u:' || user_id::text)
              FROM portal_membership WHERE tenant_id = NEW.id;
        END IF;
    ELSIF TG_TABLE_NAME = 'portal_membership' THEN
        topic := 'u:' || CASE WHEN TG_OP = 'DELETE' THEN OLD.user_id ELSE NEW.user_id END::text;
        IF TG_OP = 'UPDATE' AND OLD.user_id IS DISTINCT FROM NEW.user_id THEN
            PERFORM pg_notify('drapo_v1', 'u:' || OLD.user_id::text);
        END IF;
        PERFORM pg_notify('drapo_v1', 'admin');
    ELSIF TG_TABLE_NAME = 'auth_user' THEN
        topic := 'u:' || CASE WHEN TG_OP = 'DELETE' THEN OLD.id ELSE NEW.id END::text;
        IF (TG_OP = 'DELETE' AND OLD.is_superuser) OR (TG_OP = 'UPDATE' AND
            (OLD.is_superuser AND OLD.is_active) IS DISTINCT FROM (NEW.is_superuser AND NEW.is_active)) THEN
            -- An outstanding sponsorship requires an active administrator.
            PERFORM pg_notify('drapo_v1', 'u:' || enrollee_id::text)
              FROM portal_tenant WHERE enrollee_id IS NOT NULL;
        END IF;
        PERFORM pg_notify('drapo_v1', 'admin');
    ELSIF TG_TABLE_NAME = 'django_session' THEN
        topic := 's:' || encode(sha256(convert_to(OLD.session_key, 'UTF8')), 'hex');
    END IF;
    PERFORM pg_notify('drapo_v1', topic);
    RETURN NULL;
END;
$$;
"""

WATCH = {
    "portal_job": "INSERT OR DELETE OR UPDATE OF tenant_id, active, result, detail, stop",
    "portal_tenant": "INSERT OR UPDATE OR DELETE",
    "portal_membership": "INSERT OR UPDATE OR DELETE",
    "auth_user": "INSERT OR DELETE OR UPDATE OF is_active, is_superuser, username, password",
    "django_session": "UPDATE OR DELETE",
}


def create_notifications(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(FUNCTION)
        for table, changes in WATCH.items():
            schema_editor.execute(
                f"CREATE TRIGGER drapo_notice_v1 AFTER {changes} ON {table} "
                "FOR EACH ROW EXECUTE FUNCTION drapo_notice_v1()"
            )


def drop_notifications(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        for table in WATCH:
            schema_editor.execute(f"DROP TRIGGER IF EXISTS drapo_notice_v1 ON {table}")
        schema_editor.execute("DROP FUNCTION IF EXISTS drapo_notice_v1()")


class Migration(migrations.Migration):
    dependencies = [
        ("portal", "0006_vmos_provider"),
        ("sessions", "0001_initial"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]
    operations = [migrations.RunPython(create_notifications, drop_notifications)]
