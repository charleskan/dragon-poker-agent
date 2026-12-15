"""Neon direct endpoint. Keep migrations and advisory locks on a single backend session."""
from urllib.parse import parse_qs, unquote, urlsplit

from django.core.exceptions import ImproperlyConfigured


def postgres(url):
    try:
        parts = urlsplit(url)
        params = parse_qs(parts.query, strict_parsing=True)
        if not (
            parts.scheme in ("postgres", "postgresql") and parts.username and parts.password
            and parts.hostname and not parts.fragment and parts.path.startswith("/")
            and parts.path.count("/") == 1 and len(parts.path) > 1
            and not parts.hostname.split(".")[0].endswith("-pooler")
            and params.get("sslmode", ["verify-full"]) in (["require"], ["verify-full"])
            and params.get("channel_binding", ["require"]) == ["require"]
        ):
            raise ValueError
        config = {
            "ENGINE": "django.db.backends.postgresql",
            "HOST": parts.hostname, "PORT": parts.port or 5432,
            "USER": unquote(parts.username), "PASSWORD": unquote(parts.password),
            "NAME": unquote(parts.path[1:]),
            "CONN_HEALTH_CHECKS": True,
            "CONN_MAX_AGE": 60,
            "OPTIONS": {
                "sslmode": "verify-full", "channel_binding": "require", "connect_timeout": 20,
                "sslrootcert": "/etc/ssl/certs/ca-certificates.crt",
                "application_name": "drapo",
            },
        }
        return config
    except (ValueError, TypeError, IndexError, UnicodeError):
        raise ImproperlyConfigured("Invalid direct PostgreSQL connection settings.") from None
