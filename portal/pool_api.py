"""Admin capacity approvals and per-character consent controls."""
from datetime import timedelta
import secrets
from uuid import UUID

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from . import dispatch, pool
from .accounts import audit, tenant_for
from .http import api, Problem
from .models import Job, Membership, PoolCredential, PoolSlot


def cloud():
    if not settings.CLOUD:
        raise Problem("僅限雲端控制台。", 403)


@api(admin=True)
def overview(request):
    cloud()
    plans = dispatch.vmos_catalogue().get("plans", [])
    now = timezone.now()
    slots = PoolSlot.objects.select_related("owner", "tenant").order_by("-updated")
    return dict(plans=[{k: p[k] for k in ("price", "days", "available", "sku")} for p in plans],
                waiting=Job.objects.filter(active=True, result="pending", options__has_key="pool").count(),
                slots=[dict(id=str(s.pk), days=s.days, price=s.price,
                            state="expired" if (s.expires or s.approved_until) <= now and
                            s.state in ("approved", "idle") else s.state,
                            until=(s.expires or s.approved_until).isoformat(),
                            owner=s.owner.username if s.owner_id else "",
                            role=s.tenant.character if s.tenant_id else "") for s in slots[:100]])


@api("POST", admin=True)
def capacity(request):
    cloud()
    data = request.data
    try:
        key = UUID(str(data.get("id")))
    except ValueError:
        raise Problem("請重新核對授權編號。") from None
    if set(data) == {"id", "action"} and data["action"] == "cancel":
        with transaction.atomic():
            dispatch.lock()
            if not PoolSlot.objects.filter(pk=key, state="approved").update(state="cancelled"):
                raise Problem("授權已被使用或取消。", 409)
            audit(request.user, "取消未使用的租機授權", note=key.hex[:6])
        return {"ok": True}
    if (set(data) != {"id", "owner", "days", "sku", "price", "confirmed", "shared"}
            or data["confirmed"] is not True or data["shared"] is not (data["owner"] is None)
            or any(type(data[x]) is not int for x in ("days", "sku", "price"))
            or data["days"] not in (1, 30) or data["price"] <= 0):
        raise Problem("只接受管理員核對過的單次報價。")
    plans = dispatch.vmos_catalogue().get("plans", [])
    matches = [p for p in plans if p["available"] and
               all(p[k] == data[k] for k in ("price", "sku", "days"))]
    if len(matches) != 1:
        raise Problem("庫存或報價已變，沒有授權。", 409)
    with transaction.atomic():
        dispatch.lock()
        owner = data["owner"]
        if owner is not None and (type(owner) is not int or not User.objects.filter(pk=owner, is_active=True).exists()):
            raise Problem("請選擇有效持有人。")
        if not User.objects.filter(pk=request.user.pk, is_superuser=True, is_active=True).exists():
            raise Problem("權限已變更。", 403)
        if PoolSlot.objects.filter(pk=key).exists():
            raise Problem("此授權已處理，沒有追加額度。", 409)
        slot = PoolSlot.objects.create(
            pk=key, owner_id=owner, sponsor=request.user, price=data["price"], sku=data["sku"],
            days=data["days"], template=matches[0]["template"], approved_until=timezone.now()+timedelta(days=1))
        audit(request.user, "授權一次按需租機，不續租",
              note=f"{slot.pk.hex[:6]} · {slot.days} 日 · US${slot.price/100:.2f}")
    dispatch.wake()
    return {"ok": True}


@api("POST")
def manage(request, tid):
    cloud()
    data = request.data
    action = data.get("action")
    admin = request.user.is_superuser
    with transaction.atomic():
        dispatch.lock()
        t = tenant_for(request, tid, operate=True)
        if type(data.get("revision")) is not int or data["revision"] != t.revision:
            raise Problem("角色已更新，請重新整理。", 409)
        busy = t.jobs.select_for_update().filter(active=True).first()
        if busy and action != "pause":
            raise Problem("請先停止現有工作。", 409)
        if action == "enrol":
            if not admin:
                raise Problem("只有管理員可指定持有人。", 403)
            if (set(data) != {"revision", "action", "owner", "shared", "confirmed"}
                    or type(data["shared"]) is not bool or data["confirmed"] is not True
                    or type(data["owner"]) is not int or t.pool or t.original or t.reserved
                    or not t.enabled or t.device and not (
                        t.provider == "vmos" and t.signature and t.device)):
                raise Problem("只接受未預留的新角色或已綁定的 VMOS 角色。")
            owner = User.objects.filter(pk=data["owner"], is_active=True).first()
            member = Membership.objects.filter(user=owner, tenant=t, operate=True).first()
            if not owner or (owner.pk != request.user.pk and (owner.is_superuser or not member)):
                raise Problem("請選擇自己或具操作權限的成員。", 403)
            if t.device:
                t.handover["previous"] = dict(device=t.device, label=t.label, provider=t.provider,
                                               phone_state=t.phone_state, vmos=t.handover.pop("vmos"))
            t.provider, t.enrollee = "vmos", owner
            t.handover["pool"] = dict(owner=owner.pk, admin=request.user.pk, shared=data["shared"],
                                      membership=None if owner.is_superuser else member.pk,
                                      bound=False, paused=False, grant=secrets.token_hex(16))
            pool.detach(t)
            audit(request.user, "安排共用池引繼" if data["shared"] else "安排持有人專用池引繼", t, owner.username)
            return {"ok": True}
        if not t.pool or not (admin or pool.operator(t, request.user)):
            raise Problem("只有持有人或管理員可處理。", 403)
        if set(data) != {"revision", "action"} or action not in ("pause", "resume", "revoke"):
            raise Problem("請重新確認操作。")
        if action == "revoke":
            slot = PoolSlot.objects.select_for_update().filter(tenant=t).first()
            if slot:
                # Revocation does not authorize a new transfer or an overwrite.
                slot.state, slot.tenant = "quarantined", None
                slot.save()
            PoolCredential.objects.filter(tenant=t).delete()
            t.handover.pop("pool")
            t.handover.pop("started", None)
            t.handover.pop("vmos", None)
            previous = t.handover.pop("previous", {})
            t.device = previous.get("device")
            t.label = previous.get("label", "")
            t.provider = previous.get("provider", "vmos" if t.signature else "clousd")
            t.enrollee = None
            t.phone_state = previous.get("phone_state", {})
            if previous.get("vmos"):
                t.handover["vmos"] = previous["vmos"]
        else:
            if action == "resume" and not pool.operator(t, request.user):
                raise Problem("只有獲授權持有人可以恢復管理。", 403)
            if busy:
                dispatch.stop(busy.pk, "stop")
            t.pool["paused"] = action == "pause"
        pool.update(t)
        audit(request.user, {"pause": "暫停自動管理", "resume": "恢復自動管理", "revoke": "撤銷自動引繼並刪除保存資料"}[action], t)
    return {"ok": True}
