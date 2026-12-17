"""Owned game accounts and a read-only view of rental activity."""
import secrets
import time
from uuid import UUID

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.views.decorators.debug import sensitive_variables
from django.utils import timezone

from . import dispatch, lookup, pool, pool_secret
from .accounts import audit, can_remove_tenant, tenant_for, text
from .http import api, Problem
from .models import Job, PoolCredential, PoolSlot, Tenant


def cloud():
    if not settings.CLOUD:
        raise Problem("僅限線上控制台。", 403)


@api(admin=True)
def overview(request):
    from .master_api import summary
    cloud()
    dispatch.check_heartbeat()
    now = timezone.now()
    slots = PoolSlot.objects.select_related("tenant").exclude(state__in=("approved", "cancelled"))
    queued = Job.objects.filter(active=True, result="pending", options__has_key="pool").exclude(action="credentials")
    return dict(master=summary(), waiting=queued.count(), busy=slots.filter(state="busy").count(),
                idle=slots.filter(state="idle", expires__gt=now).count(),
                quarantined=slots.filter(state="quarantined").count(),
                slots=[dict(id=str(s.pk), days=s.days,
                            state="expired" if s.expires and s.expires <= now and s.state == "idle" else s.state,
                            until=s.expires.isoformat() if s.expires else None,
                            role=s.tenant.display_character if s.tenant_id else "") for s in slots.order_by("-updated")[:100]])


def new_pool(user):
    return dict(owner=user.pk, membership=None, shared=True, automatic=True, saved=False,
                bound=False, paused=False, grant=secrets.token_hex(16))


@sensitive_variables()
def _lookup(data, fields):
    if (set(data) != fields | {"code", "password", "confirmed"} or data["confirmed"] is not True
            or not pool_secret.valid(data["code"]) or not pool_secret.valid(data["password"])):
        raise Problem("請確認保存引繼資料，兩欄限 1 至 96 個半形英數或符號，不可含空白。")
    try:
        return lookup.for_code(data["code"])
    except ImproperlyConfigured:
        raise Problem("暫時未能核對引繼資料，請稍後再試。", 503) from None


def _duplicate(user, tag, current=None):
    """Check legacy records and concurrent saves under Dispatch before any mutation."""
    if PoolCredential.objects.filter(lookup_tag__isnull=True).exists():
        raise Problem("正在更新引繼資料索引，請稍後再試。", 503)
    duplicate = (PoolCredential.objects.filter(lookup_tag=tag).exclude(tenant_id=current)
                 .values_list("tenant_id", "tenant__owner_id").first())
    if not duplicate:
        duplicate = lookup.reservations(tag).exclude(pk=current).values_list("pk", "owner_id").first()
    if duplicate and duplicate[1] == user.pk:
        return {"duplicateAccount": str(duplicate[0])}
    if duplicate or Job.objects.filter(active=True, options__pendingLookup=tag).exists():
        raise Problem("未能使用這組引繼資料，請核對或聯絡管理員。", 409)


@api("POST")
@transaction.atomic
@sensitive_variables()
def create(request):
    cloud()
    data = request.data
    tag = _lookup(data, {"alias", "nonce"})
    alias = text(data["alias"])
    try:
        nonce = UUID(str(data["nonce"]))
    except ValueError:
        raise Problem("請重新開啟表單。") from None

    dispatch.lock()
    key = f"u{request.user.pk}-{nonce.hex}"
    t = Tenant.objects.select_for_update().filter(name=key, owner=request.user).first()
    if t:
        # A lost response can be retried with the same nonce. Never replace a later edit.
        saved = (PoolCredential.objects.filter(tenant=t, lookup_tag=tag, grant=t.pool.get("grant"))
                 .values_list("transfer_password", flat=True).first())
        if (not t.enabled or t.removing or t.alias != alias or not pool.operator(t, request.user)
                or not t.pool.get("saved") or not saved or not secrets.compare_digest(saved, data["password"])):
            raise Problem("這次新增已處理。請重新整理。", 409)
        return dict(id=str(t.pk), saved=True)

    if duplicate := _duplicate(request.user, tag):
        return duplicate
    if Tenant.objects.filter(owner=request.user, alias__iexact=alias).exists():
        raise Problem("你已使用這個別名，請換一個。", 409)
    t = Tenant.objects.create(name=key, alias=alias, character="", owner=request.user,
                              provider="vmos", label="VMOS · V08", enrollee=request.user,
                              handover={"pool": dict(new_pool(request.user), saved=True)})
    pool_secret.store(t, data["code"], data["password"], tag)
    audit(request.user, "新增個人遊戲帳號並保存引繼資料", t)
    return dict(id=str(t.pk), saved=True)


@api("POST")
@transaction.atomic
@sensitive_variables()
def manage(request, tid):
    cloud()
    data = request.data
    action = data.get("action")
    tag = _lookup(data, {"action", "revision"}) if action == "save" else None
    dispatch.lock()
    removing = action == "remove" and set(data) == {"revision", "action"}
    t = tenant_for(request, tid, operate=not (removing and request.user.is_superuser))
    if type(data.get("revision")) is not int or data["revision"] != t.revision:
        raise Problem("角色已更新，請重新整理。", 409)
    busy = t.jobs.select_for_update().filter(active=True).first()
    if removing:
        if can_remove_tenant(request.user, t):
            if not User.objects.filter(pk=request.user.pk, is_active=True, is_superuser=True).exists():
                raise Problem("管理員權限已更改，請重新登入。", 403)
            # Record the authorizing admin for the worker's final audit. A legacy
            # pool operator may be a different user, or the tenant may be disabled.
            t.handover.setdefault("removalAdmin", request.user.username)
        elif not (t.owner_id and not t.original and pool.operator(t, request.user)):
            raise Problem("未獲授權移除這個帳號。", 403)
        if busy:
            if busy.execution and busy.action != "preview":
                if not t.removing:
                    dispatch.stop(busy.pk, "stop")
                    # Keep the current lease revision so an in-flight order response
                    # can still be recorded. Never allow a new operation on this grant.
                    if t.pool:
                        t.pool.update(paused=True, removing=True)
                    else:
                        t.handover["removing"] = True
                    t.save(update_fields=["handover"])
                    audit(request.user, "停止工作並等候移除遊戲帳號", t)
                return {"ok": True, "removing": True}
            # Neither a queued job nor a preview can be controlling the handset.
            busy.stop, busy.active, busy.result, busy.options = "stop", False, "stopped", {}
            busy.detail.update(phase="stopped", message="已取消工作並移除遊戲帳號。")
            busy.save()
        pool.remove(t)
        return {"ok": True}
    if t.removing:
        raise Problem("遊戲帳號正在移除，不能再修改。", 409)
    if busy and action != "pause":
        raise Problem("請先停止現有工作，待停止後再編輯。", 409)
    if action == "automate" and set(data) == {"revision", "action", "confirmed"}:
        # Only the last successful binder can opt a dedicated VMOS role in.
        previous_actor = t.jobs.filter(action="link", result="success").values_list("actor_id", flat=True).first()
        if (data["confirmed"] is not True or t.provider != "vmos" or t.original or t.pool or t.reserved
                or not t.signature or not t.device or previous_actor != request.user.pk
                or not t.handover.get("vmos")):
            raise Problem("只接受本人已綁定的角色。", 403)
        t.handover["previous"] = dict(device=t.device, label=t.label, provider=t.provider,
                                      phone_state=t.phone_state, vmos=t.handover.pop("vmos"))
        t.handover["pool"] = new_pool(request.user)
        if not request.user.is_superuser:
            t.pool["membership"] = t.members.get(user=request.user, operate=True).pk
        t.enrollee = request.user
        pool.detach(t)
        audit(request.user, "保留原機並設定自動管理", t)
        return {"ok": True}
    owner = pool.operator(t, request.user)
    if not t.pool or not (owner or request.user.is_superuser and action == "pause"):
        raise Problem("只有持有人可以處理。", 403)
    if action == "save":
        if not owner or t.provider != "vmos":
            raise Problem("只有持有人可以保存引繼資料。", 403)
        if (t.pool.get("pendingLookup") and t.pool.get("lookupUntil", 0) > time.time()
                and t.pool["pendingLookup"] != tag):
            raise Problem("請核對新增帳號時提交的引繼資料。", 409)
        if duplicate := _duplicate(request.user, tag, t.pk):
            return duplicate
        pool.clear_pending_lookup(t, save=False)
        t.pool.update(shared=True, saved=True, bound=False, automatic=True,
                      paused=False, grant=secrets.token_hex(16))
        t.enrollee = request.user
        pool.release(t)
        pool_secret.store(t, data["code"], data["password"], tag)
        audit(request.user, "更新引繼資料及自動引繼授權", t)
        return dict(id=str(t.pk), saved=True)
    if action == "rename" and set(data) == {"action", "revision", "alias"} and t.owner_id:
        alias = text(data["alias"])
        if Tenant.objects.filter(owner=t.owner, alias__iexact=alias).exclude(pk=t.pk).exists():
            raise Problem("你已使用這個別名，請換一個。", 409)
        t.alias = alias
        t.revision += 1
        t.save(update_fields=["alias", "revision"])
        audit(request.user, "更新遊戲帳號別名", t)
        return {"ok": True}
    if set(data) != {"revision", "action"} or action not in ("pause", "resume", "revoke"):
        raise Problem("請重新確認操作。")
    if action == "revoke":
        pool.clear_pending_lookup(t, save=False)
        PoolCredential.objects.filter(tenant=t).delete()
        pool.release(t)
        if t.owner_id or not t.handover.get("previous"):
            t.pool.update(saved=False, bound=False, paused=False, grant=secrets.token_hex(16))
            t.enrollee = request.user
        else:
            t.handover.pop("pool")
            previous = t.handover.pop("previous", {})
            t.device = previous.get("device")
            t.label = previous.get("label", "")
            t.provider = previous.get("provider", "vmos" if t.signature else "clousd")
            t.enrollee = None
            t.phone_state = previous.get("phone_state", {})
            if previous.get("vmos"):
                t.handover["vmos"] = previous["vmos"]
    else:
        if busy:
            dispatch.stop(busy.pk, "stop")
        t.pool["paused"] = action == "pause"
    pool.update(t)
    audit(request.user, {"pause": "暫停自動管理", "resume": "恢復自動管理",
                         "revoke": "刪除已保存的引繼資料"}[action], t)
    return {"ok": True}
