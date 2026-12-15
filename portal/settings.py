from pathlib import Path
import os
import re
import secrets
from urllib.parse import urlsplit

BASE_DIR = Path(__file__).resolve().parents[1]
COMPONENT = os.environ.get("DRAPO_COMPONENT", "")
CLOUD = COMPONENT in ("web", "worker")
if COMPONENT and not CLOUD:
    raise ValueError("Invalid DRAPO_COMPONENT")
STATE = Path(os.environ.get("DRAPO_WEB_STATE", BASE_DIR / "private/web")).resolve()
STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
TESTING = os.getenv("DRAPO_TESTING") == "1"
ORIGIN = os.environ.get("DRAPO_ORIGIN", "http://127.0.0.1:8731").rstrip("/")
LOCAL = bool(re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]{4,5}", ORIGIN))
if CLOUD and LOCAL:
    raise ValueError("Cloud deployments require an HTTPS origin")
if not LOCAL and not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{2,5})?", ORIGIN):
    raise ValueError("Use a local HTTP origin or the public HTTPS origin")
ORIGIN_HOST = urlsplit(ORIGIN).netloc
ALLOWED_HOSTS = [urlsplit(ORIGIN).hostname]
if TESTING:
    ALLOWED_HOSTS.append("testserver")
DEBUG = False
if CLOUD:
    # Workers never authenticate browser sessions or hold the web signing key.
    SECRET_KEY = os.environ["DJANGO_SECRET_KEY"] if COMPONENT == "web" else secrets.token_urlsafe(64)
else:
    keyfile = STATE / "django.secret"
    if not keyfile.exists():
        try:
            with os.fdopen(os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
                stream.write(secrets.token_urlsafe(64))
        except FileExistsError:
            pass
    if keyfile.is_symlink() or keyfile.stat().st_mode & 0o077:
        raise ValueError("Check the private Django key file permissions")
    SECRET_KEY = keyfile.read_text().strip()
if len(SECRET_KEY) < 50:
    raise ValueError("Invalid Django key")
ROOT_URLCONF = "portal.urls"
TIME_ZONE = "UTC"
USE_TZ = True
USE_I18N = False
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "portal",
]
MIDDLEWARE = [
    "portal.http.LocalHeaders",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": STATE / "drapo.sqlite3",
        "OPTIONS": {"timeout": 12, "transaction_mode": "IMMEDIATE"},
    }
}
if CLOUD:
    from .database import postgres

    DATABASES = {"default": postgres(os.environ["DATABASE_URL"])}
    # Local authenticated proxy for the project owner. Never enable Mac-only features.
    CSRF_TRUSTED_ORIGINS = ["http://localhost:8732"]
elif TESTING:
    # Threaded job tests need the same locking semantics as the real database.
    DATABASES["default"]["TEST"] = {"NAME": STATE / "test-drapo.sqlite3"}
SESSION_COOKIE_NAME = "drapo_session_" + str(urlsplit(ORIGIN).port) if LOCAL else "__Host-drapo_session"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Strict"
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = not LOCAL
SESSION_COOKIE_AGE = 12 * 3600
CSRF_USE_SESSIONS = True
CSRF_FAILURE_VIEW = "portal.http.bad_csrf"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "no-referrer"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
if not LOCAL:
    # Cloud Run terminates TLS. The local reverse proxy must overwrite this header.
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 86400
DATA_UPLOAD_MAX_MEMORY_SIZE = 256_000
FILE_UPLOAD_MAX_MEMORY_SIZE = 1_000_000
DATA_UPLOAD_MAX_NUMBER_FILES = 6
FILE_UPLOAD_TEMP_DIR = str(STATE)
FILE_UPLOAD_PERMISSIONS = 0o600
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.ScryptPasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 12},
    },
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"null": {"class": "logging.NullHandler"}},
    "loggers": {
        name: {"handlers": ["null"], "propagate": False}
        for name in ("django.request", "django.security", "django.server")
    },
}
