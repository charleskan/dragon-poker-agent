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
        options = {k: data.get(k, False) for k in ("persistent", "all_stages", "scan_events", "sync_role")}
        if any(type(v) is not bool for v in options.values()):
            raise Problem("請核對測試授權。")
        if data.keys() - options.keys() - {"action", "game_id", "stage_ids", "rounds", "hours", "budget_micro_usd", "automatic_pool"}:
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
        persistent = options.pop("persistent")
        stages = data.get("stage_ids", [])
        if not isinstance(stages, list) or bool(stages) == options["all_stages"] or not all(isinstance(k, str) for k in stages):
            raise Problem("請選擇測試關卡。")
        quests = catalogue_for(tenant)
        if any(k not in quests or quests[k].unlock or quests[k].expired() for k in stages):
            raise Problem("所選關卡未開放、未解鎖或已截止。")
        rounds, hours = data.get("rounds"), data.get("hours")
        budget = data.get("budget_micro_usd")
        if type(rounds) is not int or not 1 <= rounds <= min(10, tenant.limit):
            raise Problem(f"每批輪數需介乎 1 至 {min(10, tenant.limit)}。")
        if not persistent and (type(hours) is not int or not 1 <= hours <= 168):
            raise Problem("有效期需介乎 1 至 168 小時。")
        if budget is not None and (type(budget) is not int or not 0 < budget < 2**53):
            raise Problem("費用上限必須為正數。")
        value = "drapo_test_" + secrets.token_urlsafe(64)
        row, _ = MCPTestGrant.objects.update_or_create(user=user, defaults=dict(
            digest=sha256(value.encode("ascii")).hexdigest(), auth_hash=user.get_session_auth_hash(),
            tenant=tenant, stage_ids=list(dict.fromkeys(stages)), rounds=rounds,
            **options, expires=None if persistent else timezone.now() + timedelta(hours=hours), budget_micro_usd=budget, pool_grant=pool_grant, job_ids=[]))
        terms = [f"{rounds} 輪/批", "長期" if persistent else f"{hours}h", "自動派機" if automatic else "只用原機"]
        terms.extend(k for k, enabled in options.items() if enabled)
        audit(user, "mcp_test_issue", tenant, ", ".join(terms))
    elif action in ("status", "revoke") and set(data) == {"action"}:
        if row and action == "revoke":
            audit(user, "mcp_test_revoke", row.tenant)
            row.delete()
            row = None
    else:
        raise Problem("請指定建立、查詢或撤銷測試授權。")
    if not row or (row.expires and row.expires <= timezone.now()) or not constant_time_compare(row.auth_hash, user.get_session_auth_hash()):
        return {"grant": None}
    result = dict(grant=dict(game_id=str(row.tenant_id), stage_ids=row.stage_ids, rounds=row.rounds,
                             used_rounds=row.used_rounds, expires=row.expires.isoformat() if row.expires else None,
                             all_stages=row.all_stages, scan_events=row.scan_events, sync_role=row.sync_role,
                             budget_micro_usd=row.budget_micro_usd, automatic_pool=bool(row.pool_grant)), endpoint=settings.ORIGIN + "/mcp/test")
    if value:
        result["token"] = value
    return result


@sensitive_variables()
def authenticate_test(header, *, lock=False):
    if not isinstance(header, str) or not re.fullmatch(r"(?i:Bearer) drapo_test_[A-Za-z0-9_-]{86}", header, re.ASCII):
        return None
    digest = sha256(header[7:].encode("ascii")).hexdigest()
    rows = MCPTestGrant.objects.select_related("user", "tenant")
    if lock:
        rows = rows.select_for_update(of=("self",))
    from django.db.models import Q
    row = rows.filter(Q(expires__isnull=True) | Q(expires__gt=timezone.now()), digest=digest).first()
    if not row:
        return None
    user = row.user
    if (row.tenant.enabled and user.is_active and user.is_superuser and user.has_usable_password()
            and constant_time_compare(row.auth_hash, user.get_session_auth_hash())):
        return row
    MCPTestGrant.objects.filter(digest=digest).delete()
    return None
