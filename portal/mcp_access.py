"""Short-lived, read-only MCP capabilities bound to the issuing administrator session."""
from base64 import urlsafe_b64encode
from datetime import timedelta
import json
import secrets

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.debug import sensitive_variables

from .http import Problem, api


NONCE = "_drapo_mcp_read"
TTL = 3600


def _box():
    # The underlying session ID must never be a readable bearer claim.
    key = salted_hmac("drapo.mcp.v1", "read-only", algorithm="sha256").digest()
    return Fernet(urlsafe_b64encode(key))


@api("POST", admin=True)
@sensitive_variables()
def token(request):
    action = request.data.get("action")
    if set(request.data) != {"action"} or action not in ("issue", "revoke"):
        raise Problem("請指定建立或撤銷連線。")
    if action == "revoke":
        request.session.pop(NONCE, None)
        return {"revoked": True}
    if not request.session.session_key or not request.user.has_usable_password():
        raise Problem("請先設定登入密碼。", 403)
    nonce = secrets.token_urlsafe(24)
    request.session[NONCE] = nonce
    until = timezone.now() + timedelta(seconds=TTL)
    raw = json.dumps([request.session.session_key, request.user.pk, nonce, int(until.timestamp())]).encode()
    return {"token": _box().encrypt(raw).decode(), "expires": until.isoformat(),
            "endpoint": settings.ORIGIN + "/mcp"}


@sensitive_variables()
def authenticate(header):
    """MCP accepts no browser cookies. Logouts, password changes and replacement revoke access."""
    if not header or len(header) > 1024 or not header.lower().startswith("bearer "):
        return None
    try:
        sid, uid, nonce, expires = json.loads(_box().decrypt(header[7:].encode(), ttl=TTL))
    except (InvalidToken, ValueError, TypeError):
        return None
    now = timezone.now()
    if expires <= now.timestamp():
        return None
    row = Session.objects.filter(session_key=sid, expire_date__gt=now).first()
    data = row.get_decoded() if row else {}
    if data.get(SESSION_KEY) != str(uid) or not constant_time_compare(data.get(NONCE, ""), nonce):
        return None
    user = User.objects.filter(pk=uid, is_active=True, is_superuser=True).first()
    if user and constant_time_compare(data.get(HASH_SESSION_KEY, ""), user.get_session_auth_hash()):
        return user
    return None
