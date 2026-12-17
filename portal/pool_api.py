"""Owned game accounts and a read-only view of rental activity."""
import secrets
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import dispatch, pool
from .accounts import audit, tenant_for, text
from .http import api, Problem
from .models import Job, PoolCredential, PoolSlot, Tenant


def cloud():
    if not settings.CLOUD:
        raise Problem("僅限線上控制台。", 403)


@api(admin=True)
def overview(request):
    cloud()
    now = timezone.now()
    slots = PoolSlot.objects.select_related("tenant").exclude(state__in=("approved", "cancelled"))
    queued = Job.objects.filter(active=True, result="pending", options__has_key="pool").exclude(action="credentials")
    return dict(waiting=queued.count(), busy=slots.filter(state="busy").count(),
                idle=slots.filter(state="idle", expires__gt=now).count(),
                quarantined=slots.filter(state="quarantined").count(),
                slots=[dict(id=str(s.pk), days=s.days,
                            state="expired" if s.expires and s.expires <= now and s.state == "idle" else s.state,
                            until=s.expires.isoformat() if s.expires else None,
                            role=s.tenant.character if s.tenant_id else "") for s in slots.order_by("-updated")[:100]])


def new_pool(user):
    return dict(owner=user.pk, membership=None, shared=True, automatic=True, saved=False,
                bound=False, paused=False, grant=secrets.token_hex(16))


@api("POST")
@transaction.atomic
def create(request):
    cloud()
    d = request.data
    if set(d) != {"alias", "character", "nonce"}:
        raise Problem("請填寫別名和遊戲角色名稱。")
    alias, character = text(d["alias"]), text(d["character"], 32)
    try:
        nonce = UUID(str(d["nonce"]))
    except ValueError:
        raise Problem("請重新開啟表單。") from None
    dispatch.lock()
    # Alias is private to its owner. The internal legacy name remains globally unique.
    key = f"u{request.user.pk}-{nonce.hex}"
    t = Tenant.objects.filter(name=key, owner=request.user).first()
    if t:
        if not t.pool or (t.alias, t.character) != (alias, character):
            raise Problem("這次新增已處理。", 409)
        return dict(id=str(t.pk))
    if Tenant.objects.filter(owner=request.user, alias__iexact=alias).exists():
        raise Problem("你已使用這個別名，請換一個。", 409)
    t = Tenant.objects.create(name=key, alias=alias, character=character, owner=request.user,
                              provider="vmos", label="VMOS · V08", enrollee=request.user,
                              handover={"pool": new_pool(request.user)})
    audit(request.user, "新增個人遊戲帳號", t)
    return dict(id=str(t.pk))


@api("POST")
@transaction.atomic
def manage(request, tid):
    cloud()
    data = request.data
    action = data.get("action")
    dispatch.lock()
    t = tenant_for(request, tid, operate=True)
    if type(data.get("revision")) is not int or data["revision"] != t.revision:
        raise Problem("角色已更新，請重新整理。", 409)
    busy = t.jobs.select_for_update().filter(active=True).first()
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
    if action == "rename" and set(data) == {"action", "revision", "alias"} and t.owner_id:
        alias = text(data["alias"])
        if Tenant.objects.filter(owner=t.owner, alias__iexact=alias).exclude(pk=t.pk).exists():
            raise Problem("你已使用這個別名，請換一個。", 409)
        t.alias = alias
        t.revision += 1
        t.save(update_fields=["alias", "revision"])
        audit(request.user, "更新遊戲帳號別名", t)
        return {"ok": True}
    if set(data) != {"revision", "action"} or action not in ("pause", "resume", "revoke", "remove"):
        raise Problem("請重新確認操作。")
    if action in ("remove", "revoke"):
        if action == "remove" and not t.owner_id:
            raise Problem("這是舊有指派角色，請使用撤銷。", 409)
        PoolCredential.objects.filter(tenant=t).delete()
        pool.release(t)
        if action == "remove":
            # Retain a tombstone for job and audit foreign keys, without a playable identity.
            t.enabled, t.signature, t.enrollee, t.alias = False, None, None, None
            t.character, t.label, t.handover = "已移除", "", {"removed": True}
            t.profile, t.preferences, t.activities = {}, {}, {}
            t.transitions.all().delete()
            t.revision += 1
            t.save()
            audit(request.user, "移除遊戲帳號並刪除引繼資料", t)
            return {"ok": True}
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
