from datetime import timedelta
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .accounts import audit
from .http import Problem
from .models import Audit, Job, MasterImage, Membership, PoolCredential, PoolSlot, ScreenIncident, Tenant

WAIT = "目前沒有可用位置，已排隊。可隨時取消。"
LOST = "工作中斷，已暫停管理。請核對角色及最後一輪結果。"
SETUP = 2100
DRAIN = 900


class RecoveryRequired(Problem):

    def __init__(self, message="未能核對原機或自動引繼授權，沒有還原或新租。請核對引繼資料。"):
        super().__init__(message, 409)


def restore_version():
    image = MasterImage.objects.only("state", "current", "update_required").filter(pk=1).first()
    if not image:
        return {}
    if image.update_required or image.state in ("queued", "running"):
        return None
    if image.current == {}:
        return {}
    if (not isinstance(image.current, dict) or not image.current.get("template")
            or type(image.current.get("generation")) is not int):
        raise RecoveryRequired("母機備份版本未能核對，暫時不能分配。")
    version = {"template": image.current["template"], "generation": image.current["generation"]}
    if "game_version" in image.current or "version_code" in image.current:
        from .master_provider import valid_version
        name, code = image.current.get("game_version"), image.current.get("version_code")
        if not valid_version(name, code):
            raise RecoveryRequired("母機遊戲版本未能核對，暫時不能分配。")
        version.update(game_version=name, version_code=code)
    return version


def scope(t):
    return None if t.pool["shared"] else t.pool["owner"]


def operator(t, user):
    p = t.pool
    if not (p and t.enabled and user and user.is_active and p["owner"] == user.pk):
        return False
    if t.owner_id:
        return t.owner_id == user.pk
    if p["membership"] is None:
        return user.is_superuser
    if hasattr(t, "_operator_membership_id"):
        return t._operator_membership_id == p["membership"]
    return Membership.objects.filter(pk=p["membership"], user=user, tenant=t, operate=True).exists()


def _transfer_grant(t, user, previous, current):
    from .models import MCPTestGrant

    if not t.pool.get("grant") or not user.is_superuser or not user.has_usable_password():
        return
    grant = MCPTestGrant.objects.filter(user=user, tenant=t, pool_grant=t.pool["grant"], sync_role=True).only(
        "job_ids", "expires", "all_stages", "stage_ids", "scan_events", "sync_role",
        "tenant", "digest", "auth_hash").first()
    if (not grant or grant.expires and grant.expires <= timezone.now()
            or grant.job_ids.count(str(previous)) != 1 or current and grant.job_ids[-1] != str(current)):
        return
    tail = grant.job_ids[grant.job_ids.index(str(previous)):]
    if current:
        latest = t.jobs.order_by("-created").values_list("pk", "action")[:len(tail)]
        if [str(pk) for pk, action in latest if action in grant.actions] != tail[::-1]:
            return
    return grant, tail


def result_request(job):
    return any(key in row for row in (job.options, job.detail)
               for key in ("resultFrom", "returnAfter", "returnClaim", "resultClaimed", "resultBinding"))


def result_granted(t, job, seconds=0):
    from django.utils.crypto import constant_time_compare
    from .jobs import _grant_binding, _single_run_slot, matches_result_request, test_pool_grant, valid_result_chain

    opts = job.options
    try:
        previous = UUID(opts.get("resultFrom"))
        after = UUID(opts["returnAfter"]) if "returnAfter" in opts else None
    except (TypeError, AttributeError, ValueError):
        return False
    pending = not job.execution
    if (not matches_result_request(job, previous, after) or t.provider != "vmos" or not t.pool
            or not job.active or job.stop or job.command or job.result != ("pending" if pending else "running")
            or job.tenant_id != t.pk or opts.get("revision") != t.revision
            or job.detail.get("requestedAction") != "sync" or "resultClaimed" in job.detail or "resultBinding" in job.detail
            or "returnClaim" in opts or "returnClaim" in job.detail
            or type(opts.get("resultBinding")) is not str
            or "resultClaimed" in opts and (pending or opts["resultClaimed"] is not True)
            or any(opts.get(k) is not False for k in ("resources", "restart", "afterLink"))
            or test_pool_grant(t, job.actor) != opts["pool"]):
        return False
    checked = _transfer_grant(t, job.actor, previous, job.pk)
    if not checked:
        return False
    grant = checked[0]
    until = timezone.now() + timedelta(seconds=seconds)
    if grant.expires and grant.expires <= until:
        return False
    slot = PoolSlot.objects.filter(tenant=t, device=t.device).first()
    if (not slot or str(slot.pk) != opts["sameSlot"] or not _single_run_slot(slot, t)
            or slot.expires <= until or not valid_result_chain(t, grant, previous, after, current=job,
                                                               slot=slot if pending else None)):
        return False
    stage = t.jobs.filter(pk=previous).values_list("detail__id", flat=True).first()
    binding = _grant_binding(grant, job.actor, job.request_key, "resultFrom", stage, str(slot.pk), str(previous))
    if not binding or not constant_time_compare(opts["resultBinding"], binding):
        return False
    if pending:
        return "slot" not in opts and slot.state == "idle" and not slot.job_id
    return (opts.get("slot") == opts["sameSlot"] and slot.state == "busy" and slot.job_id == job.pk)


def granted(t, job, *, closing=False):
    if not (t.pool and job.options.get("pool") == t.pool["grant"]
            and job.tenant_id == t.pk and operator(t, job.actor)
            and (closing or not t.pool.get("removing"))):
        return False
    if result_request(job):
        return result_granted(t, job)
    if any(k in job.options or k in job.detail for k in ("recheckHome", "resumeLogin", "calendarReceipt")):
        from .jobs import matches_home_request
        if not matches_home_request(job, True, job.options.get("recheckTransfer"), job.options.get("resumeLogin", False)):
            return False
    if "recheckTransfer" in job.options or "recheckTransfer" in job.detail:
        return bool(job.action == "sync" and job.options.get("testRun") is True
                    and job.options.get("sameSlot") and job.options.get("recheckTransfer")
                    and job.options["recheckTransfer"] == job.detail.get("recheckTransfer")
                    and t.pool["paused"] and t.pool["bound"] and t.pool["automatic"] and t.pool["saved"]
                    and t.signature and not job.options.get("vmosTransfer")
                    and not job.options.get("rentVmos") and not job.options.get("recheckScan")
                    and not job.options.get("upgrade") and not job.options.get("afterLink")
                    and _transfer_grant(t, job.actor, job.options["recheckTransfer"], job.pk))
    return (job.action in ("link", "run", "sync", "events")
            and (closing or not t.pool["paused"])
            and (job.action == "link") != t.pool["bound"]
            and (not t.pool.get("automatic") or t.pool.get("saved")))


def release(t):
    slot = PoolSlot.objects.select_for_update().filter(tenant=t).first()
    if slot:
        if slot.state != "idle" or slot.job_id or slot.device != t.device:
            raise Problem("上一項操作尚未完成交接。", 409)
        slot.tenant = None
        if slot.owner_id or not t.handover.get("vmos", {}).get("verified"):
            slot.state = "quarantined"
        slot.save()
    detach(t)


def pending_removals():
    return Tenant.objects.filter(Q(handover__pool__removing=True) | Q(handover__removing=True))


def _retired_assignments(t, slot):
    saved = {"removed": True}
    previous = t.handover.get("previous", {})
    lease = t.handover.get("vmos", {})
    retired = set(t.handover.get("retired", []))
    retired.update([previous.get("device"), previous.get("vmos", {}).get("assigned")])
    for device in (t.device, lease.get("assigned")):
        if device and (not slot or slot.device != device):
            retired.add(device)
    if any(retired):
        saved["retired"] = sorted(filter(None, retired))
    if t.handover.get("submitted") and not t.device and t.label:
        saved["retiredLabels"] = [t.label]
    if lease.get("submitted") and lease.get("order") and not slot:
        saved["retiredOrder"] = lease["order"]
    return saved


def remove(t, *, closed_job=None):
    admin = t.handover.get("removalAdmin") if not t.owner_id else None
    if t.original or not (admin or t.owner_id and t.owner_id == t.pool.get("owner")):
        raise Problem("未獲授權移除這個帳號。", 403)
    slot = PoolSlot.objects.select_for_update().filter(tenant=t).first()
    if slot:
        lease = t.handover.get("vmos", {})
        closed = (slot.state == "idle" and not slot.job_id or
                  closed_job and slot.state == "busy" and slot.job_id == closed_job.pk)
        reusable = (closed and t.pool and not slot.owner_id and slot.device and slot.device == t.device
                    and lease.get("verified") and not lease.get("imported")
                    and lease.get("assigned") == slot.device and lease.get("order") == "dp" + slot.pk.hex)
        slot.state = "idle" if reusable else "quarantined"
        slot.tenant = slot.job = None
        slot.receipt = lease
        slot.save()
    for old in PoolSlot.objects.select_for_update().filter(receipt__retryFor__tenant=str(t.pk)):
        old.receipt.pop("retryFor")
        old.save(update_fields=["receipt"])
    PoolCredential.objects.filter(tenant=t).delete()
    t.transitions.all().delete()
    ScreenIncident.objects.filter(job__tenant=t, screenshot__isnull=False).update(screenshot=None)
    retired = {"removed": True}
    if admin:
        t.members.all().delete()
        retired = _retired_assignments(t, slot)
    t.enabled, t.signature, t.enrollee, t.alias, t.device = False, None, None, None, None
    t.character, t.label, t.handover = "已移除", "", retired
    t.profile, t.preferences, t.activities, t.phone_state = {}, {}, {}, {}
    t.revision += 1
    t.save()
    if admin:
        Audit.objects.create(who=admin, tenant=t, event="移除舊租戶並解除裝置指派")
    else:
        audit(t.owner, "移除遊戲帳號並刪除引繼資料", t)


def finalize_removals(tenant_id=None):
    pending = pending_removals().select_for_update()
    if tenant_id is not None:
        pending = pending.filter(pk=tenant_id)
    for t in pending.exclude(pk__in=Job.objects.filter(active=True).values("tenant_id")):
        job = t.jobs.select_for_update().first()
        if job and job.action == "credentials" and job.stop == "stop":
            job.result, job.options = "stopped", {}
            job.detail.update(phase="stopped", message="已停止保存並移除遊戲帳號。")
            job.save(update_fields=["result", "options", "detail", "updated"])
        remove(t)


def active_slot(t, job, *, closing=False):
    return granted(t, job, closing=closing) and PoolSlot.objects.filter(
        pk=job.options.get("slot"), state="busy", job=job, tenant=t, device=t.device,
        owner_id=scope(t)).exists()


def clear_pending_lookup(t, *, save=True):
    if "pendingLookup" in t.pool or "lookupUntil" in t.pool:
        t.pool.pop("pendingLookup", None)
        t.pool.pop("lookupUntil", None)
        if save:
            t.save(update_fields=["handover"])


def update(t):
    if t.pool.get("paused"):
        clear_pending_lookup(t, save=False)
    t.revision += 1
    t.save(update_fields=["provider", "handover", "revision", "device", "label", "phone_state", "enrollee"])


def detach(t):
    t.handover.pop("vmos", None)
    t.handover.pop("started", None)
    t.device = None
    t.label = "VMOS · V08"
    t.phone_state = {}
    update(t)


def quarantine(job):
    slot = PoolSlot.objects.select_for_update().filter(job=job).first()
    if not slot:
        return
    t = Tenant.objects.select_for_update().get(pk=job.tenant_id)
    slot.receipt = dict(t.handover.get("vmos", {}))
    if job.action == "link" and job.options.get("pool"):
        slot.receipt["retryFor"] = dict(job=str(job.pk), tenant=str(t.pk),
                                        actor=job.actor_id, grant=job.options["pool"])
    slot.state = "quarantined"
    slot.job = slot.tenant = None
    slot.save()
    if t.pool:
        t.pool["paused"] = True
        detach(t)


@sensitive_variables("device_proof")
def reattach_slot(t, user, job, device_proof):
    from re import fullmatch
    from django.utils.crypto import constant_time_compare
    from .vmos import device_digest

    if type(device_proof) is not str or not fullmatch(r"[0-9a-f]{64}", device_proof):
        return
    slots = list(PoolSlot.objects.select_for_update().filter(
        sponsor=user, owner=None, state="quarantined", tenant=None, job=None,
        updated__range=(job.created, job.updated))[:2])
    if len(slots) != 1:
        return
    slot = slots[0]
    prefix = slot.pk.hex[:6]
    trail = list(Audit.objects.filter(tenant=t, at__gte=job.created).order_by("pk")[:3])
    if (len(trail) != 2 or any(entry.who != user.username for entry in trail)
            or not trail[0].at <= trail[1].at <= slot.updated
            or trail[0].event != "MCP 測試刷關" or trail[1].event != "接續原機，禁止新租及還原"
            or trail[1].note != prefix or PoolSlot.objects.filter(pk__startswith=prefix).exclude(pk=slot.pk).exists()
            or not slot.expires or slot.expires <= timezone.now() + timedelta(seconds=DRAIN)
            or not fullmatch(r"vmos-[0-9a-f]{64}", slot.device or "")
            or not constant_time_compare(device_proof, device_digest(job.pk.hex, slot.device))):
        return
    return slot


def retry_slot(t, user, *, lock=False):
    if not (operator(t, user) and t.pool.get("automatic") and t.pool.get("saved")
            and t.pool.get("paused") and not t.pool["bound"] and not t.device
            and t.enrollee_id == user.pk and not t.handover.get("vmos")):
        return
    job = t.jobs.exclude(action="preview").first()
    if (not job or job.actor_id != user.pk or job.active or job.action != "link"
            or job.result != "incomplete" or job.stop or job.detail.get("done") != 0):
        return
    slots = PoolSlot.objects.filter(state="quarantined", tenant=None, job=None, owner_id=scope(t),
                                    updated__range=(job.created, job.updated),
                                    expires__gt=timezone.now()+timedelta(seconds=SETUP))
    if lock:
        slots = slots.select_for_update()
    matches = []
    for slot in slots:
        lease = slot.receipt
        if not (slot.device and lease.get("assigned") == slot.device and not lease.get("imported")
                and lease.get("submitted") and lease.get("batch") and lease.get("restored")
                and lease.get("clone_sent") and lease.get("template") == slot.template
                and lease.get("order") == "dp" + slot.pk.hex
                and (not lease.get("transfer_sent") or lease.get("transfer_confirmed"))):
            continue
        if "retryFor" in lease:
            if lease["retryFor"] != dict(job=str(job.pk), tenant=str(t.pk), actor=user.pk,
                                         grant=t.pool["grant"]):
                continue
        else:
            if (slot.sponsor_id != user.pk or lease.get("transfer_sent") or not lease.get("prior")
                    or not lease.get("requested") or not job.created.timestamp()-2 <= lease["requested"] <= job.updated.timestamp()
                    or not any(e.get("text") == "正在為已核對的 V08 建立專用 ADB 連線。"
                               for e in job.detail.get("events", []))):
                continue
            trail = Audit.objects.filter(tenant=t, who=user.username, at__range=(job.created, job.updated))
            if (not trail.filter(event="分配位置，須先還原", note=slot.pk.hex[:6]).exists()
                    or not trail.filter(event="已核對並綁定 VMOS 子機").exists()
                    or not trail.filter(event="VMOS 子機還原完成").exists()):
                continue
        matches.append(slot)
    if len(matches) == 1:
        return matches[0]


@sensitive_variables("values")
def _can_transfer(t):
    from .identity import Identity
    from .pool_secret import read

    if (not t.enabled or t.removing or t.pool.get("paused") or not t.pool.get("automatic")
            or not t.pool.get("saved") or not t.pool.get("grant")):
        return False
    try:
        if t.pool.get("bound"):
            if not t.signature:
                return False
            Identity(t.signature)
        values = read(t)
    except ValueError:
        return False
    if not isinstance(values, list):
        return False
    try:
        return len(values) == 2 and all(isinstance(value, str) and value for value in values)
    finally:
        values.clear()


def _closed_assignment(slot, t=None, *, retiring=False, verified=True, confirmed=True):
    lease = slot.receipt
    if t and not (t.pool.get("shared") and t.pool.get("bound") and t.device == slot.device
                  and t.handover.get("vmos") == lease):
        return False
    return (not slot.owner_id and slot.device and slot.expires and isinstance(lease, dict)
            and not lease.get("imported") and not lease.get("retryFor")
            and lease.get("assigned") == slot.device and lease.get("order") == "dp" + slot.pk.hex
            and lease.get("template") == slot.template
            and (retiring or lease.get("expires") == slot.expires.isoformat())
            and lease.get("days") == slot.days and lease.get("price") == slot.price and lease.get("sku") == slot.sku
            and lease.get("batch") and all(lease.get(key) is True for key in (
                "submitted", "clone_sent", "restored", "transfer_sent"))
            and lease.get("transfer_confirmed", False) is confirmed
            and lease.get("verified", False) is verified)


def _idle_slot(slots, now, actor):
    from django.contrib.auth.models import User

    candidates = (slots.filter(state="idle", job=None, device__isnull=False,
                               expires__gt=now + timedelta(seconds=SETUP))
                  .filter(Q(receipt__imported__isnull=True) | Q(receipt__imported=False))
                  .exclude(tenant_id__in=Job.objects.filter(active=True).values("tenant_id"))
                  .order_by("updated", "id"))
    unsafe = False
    for slot in candidates:
        previous = Tenant.objects.select_for_update().get(pk=slot.tenant_id) if slot.tenant_id else None
        if previous and (previous.pool.get("paused") or previous.removing):
            continue
        if not _closed_assignment(slot, previous):
            unsafe = True
            continue
        if not previous:
            return slot
        if (not operator(previous, User.objects.filter(pk=previous.pool.get("owner")).first())
                or not _can_transfer(previous)):
            unsafe = True
            continue
        detach(previous)
        audit(actor, "已回收閒置位置，下一次引繼前須還原", previous)
        return slot
    if unsafe:
        raise RecoveryRequired("閒置位置未能安全交接，沒有還原或新租。請聯絡管理員。")


def unassigned_order(slot):
    lease = slot.receipt
    return (slot.state == "quarantined" and not any((slot.owner_id, slot.job_id, slot.tenant_id,
            slot.device, slot.expires, slot.approved_until)) and slot.days == 1 and isinstance(lease, dict)
            and lease.get("order") == "dp" + slot.pk.hex and lease.get("submitted") is True
            and lease.get("template") == slot.template and lease.get("days") == slot.days
            and lease.get("sku") == slot.sku and lease.get("price") == slot.price
            and type(lease.get("requested")) is int and isinstance(lease.get("prior"), dict)
            and all(isinstance(lease["prior"].get(k), list) for k in ("padCode", "equipmentId"))
            and not any(k in lease for k in ("assigned", "expires", "imported", "clone_sent", "batch",
                                              "restored", "transfer_sent", "transfer_confirmed", "verified")))


def _pending_order(slots, actor, now):
    from .vmos_runtime import PRICE, SKU
    candidates = slots.filter(state="quarantined", sponsor=actor, owner=None, device=None,
                              receipt__submitted=True, receipt__requested__gt=int(now.timestamp()) - 86400)
    pending = [slot for slot in candidates if unassigned_order(slot)]
    if not pending:
        return None
    slot = pending[0]
    remaining = slot.receipt["requested"] + 86400 - now.timestamp()
    if len(pending) != 1 or not SETUP < remaining <= 86400 or slot.sku != SKU or slot.price != PRICE:
        raise RecoveryRequired("原訂單不唯一、規格或剩餘租期不符，沒有另租。")
    return slot


def _prepare_restore(t, slot, version, *, resume=False):
    lease = dict(order="dp" + slot.pk.hex, template=slot.template, days=slot.days,
                 price=slot.price, sku=slot.sku)
    if version:
        slot.template = version["template"]
        lease.update(version)
    if resume:
        lease.update(submitted=True, requested=slot.receipt["requested"], prior=slot.receipt["prior"])
    if slot.device:
        lease.update(assigned=slot.device, expires=slot.expires.isoformat(), submitted=True)
    t.handover["vmos"] = lease
    t.device = slot.device
    t.label = "VMOS · V08 · " + slot.pk.hex[:6]
    update(t)


def navigation_retry_slot(t, grant, previous, stage):
    denied = Problem("未能核實原機的導航逾時，沒有恢復或另租。", 409)
    if (not t.pool.get("paused") or not grant.pool_grant or t.pool.get("grant") != grant.pool_grant
            or t.pk != grant.tenant_id or str(previous) not in grant.job_ids or not operator(t, grant.user)):
        raise denied
    job = t.jobs.first()
    if (not job or job.pk != previous or job.actor_id != grant.user_id or job.action != "run"
            or job.active or job.stop or not job.execution or job.result != "incomplete"):
        raise denied
    data = job.detail
    if (data.get("phase") != "paused" or data.get("id") != stage or data.get("count") != 1
            or any(data.get(k) != 0 for k in ("done", "sent", "verified", "victories"))
            or not data.get("usage") or any(r.get("battle_ms") or r.get("outcome") for r in data["usage"].values())
            or job.screen_incidents.filter(phase__in=("battle", "results")).exists()
            or Audit.objects.filter(tenant=t, at__gte=job.created, event__in=("暫停自動管理", "恢復自動管理")).exists()):
        raise denied
    last = job.screen_incidents.first()
    if not last or last.phase != "menu" or not last.decisions:
        raise denied
    decision = last.decisions[-1]
    if [decision.get(k) for k in ("model", "action", "outcome", "reason")] != ["local", "stop", "failed", "timeout"]:
        raise denied
    slots = list(PoolSlot.objects.select_for_update().filter(
        tenant=t, device=t.device, state="idle", job=None, updated__range=(job.created, job.updated),
        expires__gt=timezone.now() + timedelta(seconds=DRAIN))[:2])
    if len(slots) != 1 or not _closed_assignment(slots[0], t):
        raise denied
    return slots[0]


def scan_retry_slot(t, user, previous, current=None):
    from .models import MCPTestGrant
    denied = RecoveryRequired("未能核對上次掃描的原機，沒有另租或重送引繼。")
    if (not t.pool.get("shared") or not t.pool.get("bound") or not t.signature or t.device
            or t.handover.get("vmos") or not operator(t, user) or not user.is_superuser
            or not user.has_usable_password()):
        raise denied
    grant = MCPTestGrant.objects.filter(user=user, tenant=t, pool_grant=t.pool["grant"], scan_events=True).first()
    if (not grant or str(previous) not in grant.job_ids or (current and str(current) not in grant.job_ids)
            or (grant.expires and grant.expires <= timezone.now())):
        raise denied
    source = t.jobs.exclude(pk=current).exclude(
        pk__in=grant.job_ids, actor=user, action="events", active=False, execution="", result="incomplete",
        stop="", detail__phase="paused", detail__done=0).first()
    if (not source or not source.execution or str(source.pk) != str(previous) or source.actor_id != user.pk
            or source.active or source.action != "events" or source.result != "incomplete" or source.stop
            or source.detail.get("phase") != "paused" or source.detail.get("done") != 0):
        raise denied
    window = (source.created, source.updated)
    slots = list(PoolSlot.objects.select_for_update().filter(
        state="quarantined", sponsor=user, owner=None, job=None, tenant=None, updated__range=window,
        expires__gt=timezone.now() + timedelta(seconds=SETUP))[:2])
    if len(slots) != 1 or not _closed_assignment(slots[0], verified=False):
        raise denied
    slot = slots[0]
    trail = Audit.objects.filter(tenant=t, who=user.username, at__range=window)
    if not (trail.filter(note=slot.pk.hex[:6], event__in=["只核對已提交的原訂單，不再租機",
            "分配位置，須先還原"]).exists() and all(trail.filter(event=event).exists() for event in (
                "已核對並綁定 VMOS 子機", "VMOS 子機還原完成", "向日版遊戲送出一次 VMOS 引繼", "遊戲確認引繼完成"))):
        raise denied
    return slot


def transfer_not_attempted(job):
    if job.action != "sync" or job.active or not job.detail.get("recheckTransfer"):
        return False
    try:
        transfer_retry_slot(job.tenant, job.actor, job.detail["recheckTransfer"], inspect=job.pk)
    except (RecoveryRequired, TypeError, ValueError, AttributeError, KeyError):
        return False
    return True


def transfer_retry_slot(t, user, previous, current=None, *, inspect=None, home_only=False):
    from .identity import Identity

    denied = RecoveryRequired("未能核對已送出引繼的原機，沒有另租或重送。")
    p = t.pool
    if (type(home_only) is not bool or home_only and inspect is not None
            or t.provider != "vmos" or t.removing or not t.signature or t.device or "vmos" in t.handover
            or not all(p.get(k) is True for k in ("shared", "bound", "paused", "automatic", "saved"))
            or not operator(t, user) or not PoolCredential.objects.filter(tenant=t).exists()):
        raise denied
    try:
        Identity(t.signature)
    except ValueError:
        raise denied from None
    allowed = _transfer_grant(t, user, previous, current)
    if not allowed:
        raise denied
    grant, tail = allowed
    jobs = t.jobs.order_by("-created")
    slots = PoolSlot.objects.all()
    if not inspect:
        jobs, slots = jobs.select_for_update(), slots.select_for_update()
    chain = list(jobs[:len(tail)])[::-1]
    if ([str(j.pk) for j in chain] != tail or inspect and chain[-1].pk != inspect
            or any(a.updated >= b.created for a, b in zip(chain, chain[1:]))):
        raise denied
    pending = chain.pop() if current else None
    if not chain or chain[0].action not in ("run", "events") or (inspect or home_only) and len(chain) < 2:
        raise denied
    source, last = chain[0], chain[-1]
    if any(j.actor_id != user.pk or j.execution in ("", "starting") or j.active or j.result != "incomplete"
           or not isinstance(j.detail, dict)
           or j.stop or j.command or j.detail.get("phase") != "paused" or j.updated < j.created
           or any(type(j.detail.get(k, 0)) is not int or j.detail.get(k, 0) != 0
                  for k in ("sent", "verified", "victories"))
           or type(j.detail.get("done")) is not int or j.detail["done"] != 0 for j in chain):
        raise denied
    if any(j.action != "sync" or j.detail.get("recheckTransfer") != str(previous) for j in chain[1:]):
        raise denied
    data = source.detail
    if type(data.get("count")) is not int or data["count"] != 1:
        raise denied
    if source.action == "events":
        usage = data.get("usage", {})
        if (not grant.scan_events or data.get("requestedAction") != "events" or data.get("id") != "grass"
                or any(k in data for k in ("scanStage", "scanPartial", "activityCount", "tierCount", "runnableTierCount"))
                or type(usage) is not dict or not usage.keys() <= {"0"}
                or any(type(row) is not dict or any(type(v) is not int or v != 0 for v in row.values())
                       for row in (data.get("routes", {}), *usage.values()))
                or source.screen_incidents.exclude(phase__in=("login", "transfer", "unknown")).exists()):
            raise denied
    elif (not data.get("id") or not (grant.all_stages or data["id"] in grant.stage_ids)
          or any(r.get("battle_ms") or r.get("outcome") for r in data.get("usage", {}).values())
          or source.screen_incidents.filter(phase__in=("battle", "results", "selection", "loss_return")).exists()):
        raise denied
    slots = list(slots.filter(state="quarantined", sponsor=user, owner=None, job=None, tenant=None,
                              updated__range=(last.created, last.updated))[:2])
    if len(slots) != 1 or not isinstance(slots[0].receipt, dict):
        raise denied
    slot = slots[0]
    if pending and (pending.options.get("sameSlot") != str(slot.pk)
                    or any(data.get("recheckHome", False) is not home_only
                           or data.get("recheckTransfer") != str(previous) for data in (pending.options, pending.detail))):
        raise denied
    if (not _closed_assignment(slot, verified=False, confirmed=home_only)
            or slot.expires <= timezone.now() + timedelta(seconds=SETUP)
            or any(slot.receipt.get(k, False) is not home_only for k in ("transfer_ack_sent", "download_sent"))):
        raise denied
    assigned = ("分配位置，須先還原", "只核對已提交的原訂單，不再租機")
    events = ("已核對並綁定 VMOS 子機", "將已核對 VMOS 備份還原至本訂單子機", "VMOS 子機還原完成", "向日版遊戲送出一次 VMOS 引繼")
    pinned = "接續原機，禁止新租及還原"
    receipt = ("準備確認一次已核對的遊戲引繼完成提示", "遊戲確認引繼完成", "確認一次已核對的遊戲資源下載")
    forbidden = ("已核對還原後的角色名牌", "已核對角色及自動引繼授權", "暫停自動管理", "恢復自動管理",
                 "更新引繼資料及自動引繼授權", "刪除已保存的引繼資料", "保留原機並設定自動管理", "修改租戶")
    trail = list(Audit.objects.filter(Q(event__in=assigned + events + (pinned,) + receipt + forbidden)
                                      | Q(event__startswith="確認租用一部香港 VMOS"), tenant=t, at__gte=source.created)
                 .order_by("pk").values_list("event", "note", "who", "at"))
    if not trail or trail[0][0] not in assigned:
        raise denied
    if trail[0][0] == assigned[0]:
        events = (f"確認租用一部香港 VMOS V08 · US${slot.price/100:g} · {slot.days} 日 · 不續租", *events)
    expected = [(name, source) for name in (trail[0][0], *events)]
    confirmed = False
    for job in chain[1:]:
        if (job.detail.get("recheckHome", False) is not confirmed or confirmed and "operatorReceipt" in job.detail
                or "resumeLogin" in job.detail and (not confirmed or job.detail["resumeLogin"] is not True)):
            raise denied
        if "calendarReceipt" in job.detail:
            from .jobs import matches_home_request
            if not matches_home_request(job, True, str(previous), resume_login=True):
                raise denied
        expected.append((pinned, job))
        if home_only and not confirmed and len(trail) > len(expected) and trail[len(expected)][0] == receipt[0]:
            expected.extend((name, job) for name in receipt)
            confirmed = True
    if confirmed != home_only or len(trail) != len(expected) or any(a[3] > b[3] for a, b in zip(trail, trail[1:])):
        raise denied
    for (event, note, who, at), (name, job) in zip(trail, expected):
        if event != name or who != user.username or not job.created <= at <= job.updated:
            raise denied
        if (event in assigned or event == pinned) and note != slot.pk.hex[:6]:
            raise denied
    return slot


def allocate(job, offer=None):
    returning = result_request(job)
    version = restore_version()
    if version is None:
        if returning:
            raise RecoveryRequired("遊戲版本待更新，未接續結算。")
        return False
    now = timezone.now()
    t = Tenant.objects.select_for_update().get(pk=job.tenant_id)
    job.tenant = t
    slots = PoolSlot.objects.select_for_update().filter(owner_id=scope(t))
    own = PoolSlot.objects.select_for_update().filter(tenant=t).first()
    minimum = now + timedelta(seconds=DRAIN if job.action == "run" else 1200)
    resume = False
    pinned = job.options.get("sameSlot")
    transfer = job.options.get("recheckTransfer")
    home_only = job.options.get("recheckHome", False)
    if returning:
        installed = own and own.receipt.get("installed_code", own.receipt.get("version_code"))
        if (not own or not result_granted(t, job) or own.expires <= now + timedelta(seconds=DRAIN)
                or "version_code" in version and (type(installed) is not int or installed < version["version_code"])):
            raise RecoveryRequired("未能核實原機最近一局的結算，沒有租機或還原。")
    elif any(k in job.options or k in job.detail for k in ("recheckTransfer", "recheckHome", "resumeLogin", "calendarReceipt")):
        if not granted(t, job) or job.options.get("revision") != t.revision:
            raise RecoveryRequired()
    elif not _can_transfer(t):
        raise RecoveryRequired()
    if own and (own.state != "idle" or own.job_id or not own.expires
                or not _closed_assignment(own, t, retiring=own.expires <= minimum)):
        raise RecoveryRequired()
    if not own and (t.device or t.handover.get("vmos")):
        raise RecoveryRequired()
    recheck = job.options.get("recheckScan")
    if returning:
        slot = own
    elif recheck or transfer:
        slot = (transfer_retry_slot(t, job.actor, transfer, job.pk, home_only=home_only) if transfer
                else scan_retry_slot(t, job.actor, recheck, job.pk))
        if own or job.action != ("sync" if transfer else "events") or str(slot.pk) != pinned or not job.options.get("testRun"):
            raise RecoveryRequired()
        if transfer and home_only is not slot.receipt.get("transfer_confirmed", False):
            raise RecoveryRequired()
        t.device, t.label = slot.device, "VMOS · V08 · " + slot.pk.hex[:6]
        t.handover.update(vmos=dict(slot.receipt), started=True)
        update(t)
    elif pinned and job.action == "link":
        slot = slots.filter(pk=pinned, state="quarantined", job=None, tenant=None,
                            expires__gt=now + timedelta(seconds=SETUP)).first()
        if (not slot or t.device or not slot.device or slot.receipt.get("assigned") != slot.device
                or slot.receipt.get("imported") or slot.receipt.get("template") != slot.template):
            raise Problem("未能核對原機，沒有新租。", 409)
        lease = dict(slot.receipt)
        lease.pop("retryFor", None)
        t.device, t.label = slot.device, "VMOS · V08 · " + slot.pk.hex[:6]
        t.handover.update(vmos=lease, started=True)
        update(t)
    elif pinned and (not own or str(own.pk) != pinned or own.expires <= minimum):
        raise Problem("原機不可用，沒有另行租機。", 409)
    elif own and own.expires > minimum:
        slot = own
        installed = own.receipt.get("installed_code", own.receipt.get("version_code"))
        if not pinned and type(installed) is int and 0 < installed < version.get("version_code", 0):
            job.options["upgrade"] = True
    else:
        if own:
            own.state, own.tenant = "retired", None
            own.save()
            detach(t)
            job.options["revision"] = t.revision
        slot = None
        if t.pool.get("shared") and t.pool.get("automatic") and t.pool.get("saved"):
            slot = _pending_order(slots, job.actor, now)
            resume = slot is not None
        if not slot:
            slot = _idle_slot(slots, now, job.actor)
        if not slot and t.pool.get("automatic") and t.pool.get("saved"):
            from .vmos_runtime import PRICE, SKU
            if (offer and offer.get("available") is True and offer.get("price") == PRICE
                    and offer.get("sku") == SKU and offer.get("template")
                    and (not version or offer["template"] == version["template"])
                    and not PoolSlot.objects.filter(state="busy", device=None).exists()):
                slot = PoolSlot.objects.create(pk=uuid4(), sponsor=job.actor, days=1,
                                               sku=SKU, price=PRICE, template=offer["template"])
        if not slot:
            if job.detail.get("phase") != "waiting":
                job.detail.update(phase="waiting", message=WAIT)
                job.save(update_fields=["detail", "options", "updated"])
            return False
        _prepare_restore(t, slot, version, resume=resume)
    slot.state, slot.job, slot.tenant = "busy", job, t
    slot.save()
    job.options.update(slot=str(slot.pk), revision=t.revision, rentVmos=not t.device and not resume,
                       vmosTransfer=not recheck and not transfer and (not own or slot.pk != own.pk),
                       vmosDownload=not recheck and not home_only and not returning)
    job.detail.update(phase="check", message="已分配位置，正在核對角色。")
    event = "沿用角色" if not job.options["vmosTransfer"] else "分配位置，須先還原"
    if resume:
        event = "只核對已提交的原訂單，不再租機"
    audit(job.actor, "接續原機，禁止新租及還原" if pinned else event, t, slot.pk.hex[:6])
    return True


def refresh_after_probe(rental, installed_code):
    from .dispatch import lock

    runner = rental.runner
    with transaction.atomic():
        lock()
        version = restore_version()
        if version is None:
            raise RecoveryRequired("母機備份待更新，已保留原機。")
        if "version_code" not in version:
            return False
        if type(installed_code) is not int or not 0 < installed_code <= 2_147_483_647:
            raise RecoveryRequired("未能核對原機遊戲版本，沒有還原。")
        if installed_code >= version["version_code"]:
            return False
        t = Tenant.objects.select_for_update().get(pk=rental.t.pk)
        job = (Job.objects.select_for_update(of=("self",)).select_related("actor")
               .filter(pk=runner.job_id, tenant=t, action=runner.action,
                       active=True, result="running", stop="", command="").first())
        if getattr(runner, "same_slot", None) or (job and job.options.get("sameSlot")):
            raise RecoveryRequired("本次只獲授權接續原機，沒有還原或新租。")
        if (not job or job.action not in ("sync", "run", "events")
                or not job.execution or job.execution != getattr(runner, "execution", None)
                or rental.stop.is_set() or rental.just_restored or not granted(t, job)
                or job.options.get("rentVmos") is not False or job.options.get("vmosTransfer") is not False
                or job.options.get("revision") != t.revision or t.revision != rental.t.revision
                or t.device != rental.t.device or t.handover.get("vmos") != rental.lease
                or t.device in rental.client.imports):
            raise RecoveryRequired("原機任務或授權已變更，沒有還原。")
        slot = PoolSlot.objects.select_for_update().filter(state="busy", job=job, tenant=t).first()
        if (not slot or str(slot.pk) != job.options.get("slot") or not _closed_assignment(slot, t)
                or not _can_transfer(t)):
            raise RecoveryRequired()
        if slot.expires <= timezone.now() + timedelta(seconds=SETUP):
            raise RecoveryRequired("原機租期不足以完成還原及引繼，沒有還原或新租。")
        _prepare_restore(t, slot, version)
        slot.save(update_fields=["template", "updated"])
        job.options.update(revision=t.revision, vmosTransfer=True, vmosDownload=True)
        job.save(update_fields=["options", "updated"])
        audit(job.actor, "原機遊戲版本較舊，須還原母機備份並重新引繼", t, slot.pk.hex[:6])
    rental.t.handover, rental.t.revision = t.handover, t.revision
    runner.vmos_transfer = runner.vmos_download = True
    return True


def interrupted(job, message=LOST):
    t = Tenant.objects.select_for_update().get(pk=job.tenant_id)
    if t.pool.get("removing"):
        remove(t)
        job.result, job.active, job.options = "stopped", False, {}
        job.detail.update(phase="stopped", message="工作已中止，遊戲帳號已移除。")
        job.save(update_fields=["result", "active", "options", "detail", "updated"])
        return
    if job.action == "credentials":
        clear_pending_lookup(t)
    quarantine(job)
    job.result, job.active, job.options = "error", False, {}
    job.detail.update(phase="paused", message=message)
    job.save(update_fields=["result", "active", "options", "detail", "updated"])


def _worker_control(job, runner, slot, initial):
    from .worker_version import worker_version

    if (not initial or not job.execution or not slot.device or runner.pool_closed is not True
            or slot.receipt.get("verified") is not True or slot.receipt.get("assigned") != slot.device
            or getattr(runner, "_worker_session", None) != (job.pk, job.execution, "dp" + slot.pk.hex, slot.device)):
        return False
    before, data = initial.detail, job.detail
    routes = data.get("routes", {})
    return (initial.pk == runner.job_id == job.pk and initial.execution == runner.execution == job.execution
            and initial.options.get("slot") == job.options.get("slot") == str(slot.pk)
            and initial.options.get("testRun") is True and job.options.get("testRun") is True
            and initial.action == runner.action == job.action == data.get("requestedAction") == "run"
            and before.get("id") == data.get("id") and before.get("count") == data.get("count") == 1
            and before.get("events") == [] and all(before.get(k) == 0 for k in ("done", "sent", "verified"))
            and not any(k in before for k in ("victories", "plays", "routes", "usage", "reuse_trace",
                                              "worker_version", "workerControl"))
            and data.get("worker_version") == worker_version() and data.get("phase") == "off"
            and not job.command and not job.stop and not getattr(runner, "pool_conflict", False)
            and not any(flag.is_set() for flag in (runner.ready, runner.store_requested, runner.play_resume,
                                                  runner.stop, runner.finish))
            and getattr(runner, "operator_receipt", None) is None and "operatorReceipt" not in data
            and "operatorReceipt" not in job.options and runner.allow_codex is False and runner.router.agent is None
            and type(routes) is dict and not any(counts.get(k) for counts in (routes, runner.router.counts)
                                                for k in ("codex", "agentInputs")))


def finish(job, t, runner, detail, device, *, initial=None):
    lease = t.handover.get("vmos", {})
    slot = PoolSlot.objects.select_for_update().get(job=job, tenant=t, state="busy")
    linked = job.action == "link"
    success = detail["result"] == "success"
    removing = t.pool.get("removing")
    manual_stop = (not linked or removing) and job.stop == "stop" and t.pool.get("paused")
    verified = (device.get("state") == "leased" and getattr(runner, "pool_closed", False)
                and lease.get("verified") and t.device == slot.device and slot.device
                and (t.revision == runner.tenant.revision or manual_stop)
                and active_slot(t, job, closing=manual_stop))
    if removing:
        safe = verified and not getattr(runner, "pool_conflict", False) and detail["result"] != "error"
        remove(t, closed_job=job if safe else None)
        detail.update(result="stopped", phase="stopped", message="已停止工作並移除遊戲帳號。")
        return False
    if manual_stop:
        detail.update(result="stopped", phase="paused", message="已暫停管理，不會自動續跑。")
    if (not slot.device and not lease.get("submitted") and not job.stop
            and getattr(runner, "pool_unavailable", False)):
        from .models import Dispatch
        slot.delete()
        Dispatch.objects.filter(pk=1).update(vmos_inventory=None, vmos_at=timezone.now())
        detach(t)
        job.options = dict(pool=t.pool["grant"], revision=t.revision, resources=False, restart=False,
                           afterLink=bool(job.options.get("afterLink")))
        job.execution = ""
        detail.pop("result", None)
        detail.update(phase="waiting", message=WAIT)
        return True
    if linked and verified and success and not job.stop:
        from .identity import Identity
        tag = runner.new_identity
        saved = t.pool.get("saved") and PoolCredential.objects.filter(tenant=t).exists()
        if (not saved or not tag or not lease.get("transfer_sent")
                or not t.character and not t.signature and not t.confirmed_personal_transfer
                or t.signature and not Identity(t.signature).matches(tag.label)
                or any(Identity(raw).matches(tag.label) for raw in Tenant.objects.exclude(pk=t.pk)
                       .exclude(signature=None).values_list("signature", flat=True))):
            verified = False
        else:
            t.signature, t.enrollee = tag.raw, None
            t.pool["bound"] = True
            prior = t.handover.pop("previous", None)
            if prior and prior.get("device"):
                t.handover.setdefault("retired", []).append(prior["device"])
            audit(job.actor, "已核對角色及自動引繼授權", t)
    elif linked:
        verified = False
    if job.options.get("recheckTransfer"):
        verified = (verified and success and not job.stop and not getattr(runner, "pool_conflict", False)
                    and lease.get("transfer_ack_sent") is True and lease.get("transfer_confirmed") is True
                    and (not job.options.get("recheckHome") or lease.get("download_sent") is True)
                    and lease.get("verified") is True)
        if verified:
            t.pool["paused"] = False
            audit(job.actor, "恢復自動管理", t, job.options["recheckTransfer"])
    if not verified:
        quarantine(job)
        reason = detail.get("message") if not success else None
        if not reason:
            reason = "未能核對操作結果或角色，已隔離原機。"
        detail.update(phase="paused", result="stopped" if job.stop else "incomplete",
                      message=reason + " 已暫停管理。")
        return False
    if not result_request(job) and not job.stop and not getattr(runner, "pool_conflict", False):
        from .game_memory import finish_memory
        finish_memory(runner, detail["result"])
    slot.job = None
    slot.receipt = lease
    migrate = (job.action == "run" and getattr(runner, "pool_drain", False)
               and not job.stop and success and 0 < detail["done"] < detail["count"])
    if not manual_stop and (getattr(runner, "pool_conflict", False) or detail["result"] == "error"):
        migrate = False
        t.pool["paused"] = True
        reason = detail.get("message") if detail["result"] == "incomplete" else None
        detail.update(phase="paused", result="incomplete",
                      message=(reason or "登入或戰鬥狀態不明。") + " 已暫停管理。核對後才可恢復。")
    if (linked and detail["result"] == "success" and job.options.get("afterLink")
            and not job.stop and not t.pool.get("paused")):
        slot.state = "idle"
        t.phone_state = device
        job.action = "run"
        job.execution = ""
        pinned = job.options.get("sameSlot")
        job.options = dict(pool=t.pool["grant"], revision=t.revision+1, resources=False, restart=False)
        if pinned:
            job.options["sameSlot"] = pinned
        detail.pop("result", None)
        detail.update(phase="queued", message="已核對角色，正在準備刷關。")
        migrate = True
    elif migrate:
        slot.state, slot.tenant = "retired", None
        t.device, t.label, t.phone_state = None, "VMOS · V08", {}
        t.handover.pop("vmos")
        job.options = dict(pool=t.pool["grant"], revision=t.revision+1, resources=False, restart=False)
        job.execution = ""
        detail.pop("result", None)
        detail.update(phase="migrating", message="本輪已結算，正在安排續跑。")
        audit(job.actor, "租期將結束，已保存進度等候續跑", t, str(detail["done"]))
    else:
        slot.state = "idle"
        t.phone_state = device
        if detail["result"] in ("success", "incomplete") and _worker_control(job, runner, slot, initial):
            detail["workerControl"] = "vmos_session_v1"
    slot.save()
    t.revision += 1
    t.save()
    return migrate
