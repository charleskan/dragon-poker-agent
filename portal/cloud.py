"""Cloud Run entry point, strictly separate web and worker credentials."""
import os
import sys


def initialize():
    """A direct PostgreSQL session serializes cold starts, including first migration."""
    from django.contrib.auth import get_user_model
    from django.core.management import call_command
    from django.db import connection, transaction

    bootstrap = os.environ.pop("DRAPO_INITIAL_ADMIN", "")
    if connection.vendor != "postgresql" or not 32 <= len(bootstrap) <= 128:
        raise RuntimeError("Invalid bootstrap configuration")
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '90s'")
            cursor.execute("SELECT pg_advisory_lock(178556044, 101)")
        call_command("migrate", interactive=False, verbosity=0)
        users = get_user_model().objects
        with transaction.atomic():
            if not users.exists():
                users.create_superuser(username="admin", password=bootstrap)
            elif not users.filter(is_active=True, is_superuser=True).exists():
                raise RuntimeError("No active admin")
    finally:
        # Also releases the session advisory lock following a failed migration.
        connection.close()


def main():
    os.umask(0o077)
    component = os.environ.get("DRAPO_COMPONENT")
    if component not in ("web", "worker") or os.environ.get("DRAPO_TESTING"):
        raise RuntimeError("Expected a production component")
    worker_keys = ("CLOUSD_API_KEY", "VMOS_ACCESS_KEY", "VMOS_SECRET_KEY", "VMOS_CREDENTIALS")
    if (component == "web" and any(k in os.environ for k in worker_keys) or
            component == "worker" and any(k in os.environ for k in ("DRAPO_INITIAL_ADMIN", "DJANGO_SECRET_KEY"))):
        raise RuntimeError("Mixed credential scopes")
    os.environ["DJANGO_SETTINGS_MODULE"] = "portal.settings"
    import django
    django.setup()
    if component == "worker":
        if sys.argv[1:] == ["vmos-check"]:
            from .vmos_runtime import check_worker
            check_worker()
            return
        if sys.argv[1:]:
            raise RuntimeError("Unknown worker command")
        from . import dispatch
        dispatch.main()
        return

    from django.core.wsgi import get_wsgi_application
    from waitress import serve
    initialize()
    # No readiness socket exists until the schema and first account are ready.
    serve(get_wsgi_application(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")),
          threads=8, max_request_body_size=128000, trusted_proxy="*",
          trusted_proxy_headers={"x-forwarded-proto"}, clear_untrusted_proxy_headers=True,
          expose_tracebacks=False)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print("Drapo startup or execution failed:", type(exc).__name__,
              os.path.basename(frame.filename), frame.lineno, frame.name, file=sys.stderr)
        sys.exit(1)
