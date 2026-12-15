"""Explicit opt-in for the PostgreSQL test matrix, never loaded by the service."""
import os

from .settings import *  # noqa: F403

if not TESTING or CLOUD or os.environ.get("DATABASE_URL"):
    raise RuntimeError("Use manage.py test in a dedicated test environment")
socket = os.environ.get("DRAPO_TEST_SOCKET", "")
if socket and (not Path(socket).is_absolute() or Path(socket).stat().st_mode & 0o077):
    raise RuntimeError("The PostgreSQL socket directory must be private")
DATABASES = {"default": {
    "ENGINE": "django.db.backends.postgresql",
    "USER": "drapo_test", "NAME": "drapo",
    "HOST": socket or "127.0.0.1",
    "PORT": os.environ.get("DRAPO_TEST_PORT", "5432"),
    "PASSWORD": os.environ.get("DRAPO_TEST_PASSWORD", ""),
}}
