"""Independent admin credentials for read access and bounded game tests."""
from datetime import timedelta
from hashlib import sha256
import re
import secrets
from uuid import UUID

from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.debug import sensitive_variables

from .http import Problem, api
from .models import MCPTestGrant, MCPToken


def _admin(request):
    # Serialize requests across browsers and recheck authority after acquiring the lock.
    user = User.objects.select_for_update(no_key=True).filter(pk=request.user.pk, is_active=True, is_superuser=True).first()
    if (not user or not request.session.session_key
            or not constant_time_compare(request.session.get(HASH_SESSION_KEY, ""), user.get_session_auth_hash())):
        raise Problem("登入狀態已更新，請重新登入。", 403)
    return user


@api("POST", admin=True)
@transaction.atomic
@sensitive_variables()
def token(request):
    action = request.data.get("action")
    if set(request.data) != {"action"} or action not in ("issue", "revoke"):
        raise Problem("請指定建立或撤銷連線。")

    user = _admin(request)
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


@api("POST", admin=True)
@transaction.atomic
@sensitive_variables()
def test_grant(request):
    from .accounts import audit, tenant_for
    from .jobs import catalogue_for, test_pool_grant

    data = request.data
    action = data.get("action")
    user = _admin(request)
    row = MCPTestGrant.objects.select_for_update().filter(user=user).first()
    value = None
    if action == "issue":
        if not user.has_usable_password():
            raise Problem("請先設定登入密碼。", 403)
        if data.keys() - {"action", "game_id", "stage_ids", "rounds", "hours", "budget_micro_usd", "automatic_pool"}:
            raise Problem("請檢查測試授權設定。")
        try:
            game_id = UUID(str(data.get("game_id")))
        except ValueError:
            raise Problem("請選擇測試帳號。") from None
        tenant = tenant_for(request, game_id, operate=True)
        if tenant.provider != "vmos":
            raise Problem("請選擇 VMOS 測試帳號。")
        automatic = data.get("automatic_pool", False)
        if type(automatic) is not bool:
            raise Problem("請核對派機選項。")
        pool_grant = test_pool_grant(tenant, user) if automatic else None
        if automatic and not pool_grant:
            raise Problem("只有已綁定並啟用自動管理的帳號持有人可授權自動派機。", 403)
        stages = data.get("stage_ids")
        if not isinstance(stages, list) or not stages or not all(isinstance(k, str) for k in stages):
            raise Problem("請選擇測試關卡。")
        quests = catalogue_for(tenant)
        if any(k not in quests or quests[k].unlock or quests[k].expired() for k in stages):
            raise Problem("所選關卡未開放、未解鎖或已截止。")
        rounds, hours = data.get("rounds"), data.get("hours")
        budget = data.get("budget_micro_usd")
        if type(rounds) is not int or not 1 <= rounds <= min(10, tenant.limit):
            raise Problem(f"每批輪數需介乎 1 至 {min(10, tenant.limit)}。")
        if type(hours) is not int or not 1 <= hours <= 168:
            raise Problem("有效期需介乎 1 至 168 小時。")
        if budget is not None and (type(budget) is not int or not 0 < budget < 2**53):
            raise Problem("費用上限必須為正數。")
        value = "drapo_test_" + secrets.token_urlsafe(64)
        row, _ = MCPTestGrant.objects.update_or_create(user=user, defaults=dict(
            digest=sha256(value.encode("ascii")).hexdigest(), auth_hash=user.get_session_auth_hash(),
            tenant=tenant, stage_ids=list(dict.fromkeys(stages)), rounds=rounds,
            expires=timezone.now() + timedelta(hours=hours), budget_micro_usd=budget, pool_grant=pool_grant, job_ids=[]))
        audit(user, "mcp_test_issue", tenant, f"{rounds} 輪/批, {hours}h, " + ("自動派機" if automatic else "只用原機"))
    elif action in ("status", "revoke") and set(data) == {"action"}:
        if row and action == "revoke":
            audit(user, "mcp_test_revoke", row.tenant)
            row.delete()
            row = None
    else:
        raise Problem("請指定建立、查詢或撤銷測試授權。")
    if not row or row.expires <= timezone.now() or not constant_time_compare(row.auth_hash, user.get_session_auth_hash()):
        return {"grant": None}
    result = dict(grant=dict(game_id=str(row.tenant_id), stage_ids=row.stage_ids, rounds=row.rounds,
                             used_rounds=row.used_rounds, expires=row.expires.isoformat(),
                             budget_micro_usd=row.budget_micro_usd, automatic_pool=bool(row.pool_grant)), endpoint=settings.ORIGIN + "/mcp/test")
    if value:
        result["token"] = value
    return result


@sensitive_variables()
def authenticate_test(header, *, lock=False):
    """Check current authority on every call. Serialize starts against rotation and revocation."""
    if not isinstance(header, str) or not re.fullmatch(r"(?i:Bearer) drapo_test_[A-Za-z0-9_-]{86}", header, re.ASCII):
        return None
    digest = sha256(header[7:].encode("ascii")).hexdigest()
    rows = MCPTestGrant.objects.select_related("user", "tenant")
    if lock:
        rows = rows.select_for_update(of=("self",))
    row = rows.filter(digest=digest, expires__gt=timezone.now()).first()
    if not row:
        return None
    user = row.user
    if (row.tenant.enabled and user.is_active and user.is_superuser and user.has_usable_password()
            and constant_time_compare(row.auth_hash, user.get_session_auth_hash())):
        return row
    MCPTestGrant.objects.filter(digest=digest).delete()
    return None
