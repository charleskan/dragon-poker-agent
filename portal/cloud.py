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


def _check_jev():
    """Check the worker's model access using only a generated loading screen."""
    from contextlib import closing

    import cv2 as cv
    import numpy as np
    from drapo.jev import JevClient
    from drapo.jev_prompts import questions

    frame = np.zeros((1200, 540, 3), dtype=np.uint8)
    cv.putText(frame, "Loading...", (155, 600), cv.FONT_HERSHEY_SIMPLEX, 1.4,
               (255, 255, 255), 3, cv.LINE_AA)
    with closing(JevClient(os.environ.get("OPENROUTER_API_KEY", ""), timeout=10)) as client:
        decision = client.decide(frame, **questions("confirm"))
    if decision.choice not in ("wait", "stop") or decision.box is not None or decision.valid != 0:
        raise RuntimeError("Unexpected Jev check result")
    print("Jev check OK", decision.choice, flush=True)


def _backfill_lookups():
    """Index existing grants under the same lock used for saving or revoking them."""
    from django.conf import settings
    from django.db import transaction
    from . import dispatch, lookup, pool_secret
    from .models import PoolCredential

    if settings.COMPONENT != "worker":
        raise RuntimeError("Expected a worker")
    updated = 0
    try:
        # Validate configuration even on an empty database or a repeat run.
        lookup.for_digest("0" * 64)
        with transaction.atomic():
            dispatch.lock()
            missing = PoolCredential.objects.filter(lookup_tag__isnull=True)
            rows = missing.select_for_update().select_related("tenant").only("tenant__provider", "tenant__handover")
            for row in rows:
                if "removed" in row.tenant.handover:
                    raise ValueError("Unexpected removed account")
                values = pool_secret.read(row.tenant)
                try:
                    if not isinstance(values, list) or len(values) != 2:
                        raise ValueError("Invalid credential")
                    tag = lookup.for_code(values[0])
                finally:
                    if isinstance(values, list):
                        values.clear()
                if missing.filter(pk=row.pk).update(lookup_tag=tag) != 1:
                    raise RuntimeError("Credential changed")
                updated += 1
            if missing.exists():
                raise RuntimeError("Incomplete lookup index")
    except Exception:
        # A database uniqueness error can include a tag in its message.
        raise RuntimeError("Lookup backfill failed") from None
    print(f"Lookup backfill OK updated={updated} remaining=0", flush=True)


def main():
    os.umask(0o077)
    component = os.environ.get("DRAPO_COMPONENT")
    if component not in ("web", "worker") or os.environ.get("DRAPO_TESTING"):
        raise RuntimeError("Expected a production component")
    worker_keys = ("CLOUSD_API_KEY", "VMOS_ACCESS_KEY", "VMOS_SECRET_KEY", "VMOS_CREDENTIALS",
                   "OPENROUTER_API_KEY")
    if (component == "web" and any(k in os.environ for k in worker_keys) or
            component == "worker" and any(k in os.environ for k in ("DRAPO_INITIAL_ADMIN", "DJANGO_SECRET_KEY"))):
        raise RuntimeError("Mixed credential scopes")
    if sys.argv[1:2] in (["vision-check"], ["vision-menu-check"]):
        if component != "worker" or len(sys.argv) != 2:
            raise RuntimeError("Invalid vision check command")
        from drapo.vision_agent import VisionError, check, check_menu
        try:
            if sys.argv[1] == "vision-check":
                check()
            else:
                check_menu()
        except VisionError as exc:
            if exc.reason in ("timeout", "invalid", "unavailable"):
                print("Vision check failed", exc.reason, flush=True)
            raise
        return
    if sys.argv[1:2] == ["jev-check"]:
        if component != "worker" or len(sys.argv) != 2:
            raise RuntimeError("Invalid Jev check command")
        _check_jev()
        return

    os.environ["DJANGO_SETTINGS_MODULE"] = "portal.settings"
    import django
    django.setup()
    if sys.argv[1:2] == ["backfill-lookups"]:
        if component != "worker" or len(sys.argv) != 2:
            raise RuntimeError("Invalid lookup backfill command")
        _backfill_lookups()
        return
    if component == "worker":
        if sys.argv[1:] == ["master-check"]:
            from .master import check_source
            check_source()
            return
        if sys.argv[1:] == ["vmos-check"]:
            from .vmos_runtime import check_worker
            check_worker()
            return
        if sys.argv[1:]:
            raise RuntimeError("Unknown worker command")
        from . import dispatch
        dispatch.main()
        return

    from .api import serve
    initialize()
    # No readiness socket exists until the schema and first account are ready.
    serve("0.0.0.0", int(os.environ.get("PORT", "8080")))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print("Drapo startup or execution failed:", type(exc).__name__,
              os.path.basename(frame.filename), frame.lineno, frame.name, file=sys.stderr)
        sys.exit(1)
