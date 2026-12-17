"""One persistent, revocable read-only MCP token per administrator."""
from hashlib import sha256
import re
import secrets

from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY
from django.contrib.auth.models import User
from django.db import transaction
from django.utils.crypto import constant_time_compare
from django.views.decorators.debug import sensitive_variables

from .http import Problem, api
from .models import MCPToken


@api("POST", admin=True)
@transaction.atomic
@sensitive_variables()
def token(request):
    action = request.data.get("action")
    if set(request.data) != {"action"} or action not in ("issue", "revoke"):
        raise Problem("請指定建立或撤銷連線。")

    # Serialize requests across browsers and recheck authority after acquiring the lock.
    user = User.objects.select_for_update().filter(pk=request.user.pk, is_active=True, is_superuser=True).first()
    if (not user or not request.session.session_key
            or not constant_time_compare(request.session.get(HASH_SESSION_KEY, ""), user.get_session_auth_hash())):
        raise Problem("登入狀態已更新，請重新登入。", 403)
    if action == "revoke":
        MCPToken.objects.filter(user=user).delete()
        return {"revoked": True}
    if not user.has_usable_password():
        raise Problem("請先設定登入密碼。", 403)

    value = "drapo_mcp_" + secrets.token_urlsafe(64)
    MCPToken.objects.update_or_create(user=user, defaults={
        "digest": sha256(value.encode("ascii")).hexdigest(),
        "auth_hash": user.get_session_auth_hash(),
    })
    return {"token": value, "expires": None, "endpoint": settings.ORIGIN + "/mcp"}


@sensitive_variables()
def authenticate(header):
    """Recheck the account on every request. Former session-bound tokens are not accepted."""
    if not isinstance(header, str) or not re.fullmatch(r"(?i:Bearer) drapo_mcp_[A-Za-z0-9_-]{86}", header, re.ASCII):
        return None
    digest = sha256(header[7:].encode("ascii")).hexdigest()
    row = MCPToken.objects.select_related("user").filter(digest=digest).first()
    if not row:
        return None
    user = row.user
    if (user.is_active and user.is_superuser and user.has_usable_password()
            and constant_time_compare(row.auth_hash, user.get_session_auth_hash())):
        return user
    # A new issue may have replaced this row during authentication.
    MCPToken.objects.filter(user_id=user.pk, digest=digest).delete()
    return None
