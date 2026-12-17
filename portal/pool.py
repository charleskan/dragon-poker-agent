"""Durable allocation. Mutations lock Dispatch first. No provider I/O under that lock."""
from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .accounts import audit
from .http import Problem
from .models import Audit, Job, MasterImage, Membership, PoolCredential, PoolSlot, ScreenIncident, Tenant

WAIT = "目前沒有可用位置，已排隊。可隨時取消。"
LOST = "工作中斷，已暫停管理。請核對角色及最後一輪結果。"
# Allow the first restore, download and identity check to finish before a lease ends.
SETUP = 2100
DRAIN = 900


class RecoveryRequired(Problem):
    """Refuse an unsafe handoff before changing the original assignment."""

    def __init__(self, message="未能核對原機或自動引繼授權，沒有還原或新租。請核對引繼資料。"):
        super().__init__(message, 409)


def restore_version():
    """Read under the dispatch lock. An empty version uses the original worker backup."""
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
    # Never copy provider identifiers or other maintenance metadata into a lease.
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


def granted(t, job, *, closing=False):
    if not (t.pool and job.options.get("pool") == t.pool["grant"]
            and job.tenant_id == t.pk and operator(t, job.actor)
            and (closing or not t.pool.get("removing"))):
        return False
    if job.action == "credentials":
        return job.options.get("revision") == t.revision
    return (job.action in ("link", "run", "sync", "events")
            and (closing or not t.pool["paused"])
            and (job.action == "link") != t.pool["bound"]
            and (not t.pool.get("automatic") or t.pool.get("saved")))


def release(t):
    """Release a closed slot for a full restore. Never pass on the old lease flags."""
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
    """A dedicated or imported handset never becomes a shared slot on removal."""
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
    """Finalize an authorized deletion under Dispatch and Tenant locks.

    Only a verified idle slot, or the exact job returning from a confirmed
    ADB close, may supply a shared handset for the next clean restore.
    """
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
    # Discard any earlier recovery grant without releasing its quarantined phone.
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
    """Finish deferred removals after non-handset workers exit, under dispatch.lock()."""
    pending = pending_removals().select_for_update()
    if tenant_id is not None:
        pending = pending.filter(pk=tenant_id)
    for t in pending.exclude(pk__in=Job.objects.filter(active=True).values("tenant_id")):
        # A save may see the revoked challenge before the dispatcher's stop event.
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
    """Drop a first-save reservation on a locked tenant, leaving any saved code intact."""
    if "pendingLookup" in t.pool or "lookupUntil" in t.pool:
        t.pool.pop("pendingLookup", None)
        t.pool.pop("lookupUntil", None)
        if save:
            t.save(update_fields=["handover"])


def update(t):
    # A pause may have cancelled the queued save on another Tenant instance.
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
    # A lost acknowledgement is never permission to clone or buy again.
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


def retry_slot(t, user, *, lock=False):
    """Only the same owner and same failed binding can recover a paid handset."""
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
            # Old quarantines have no retry marker. Only an original, newly paid
            # assignment with an unambiguous audit trail before input qualifies.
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
    """The worker must still be able to open the grant for this exact account."""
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


def _closed_assignment(slot, t=None, *, retiring=False):
    """Only a completed handoff can authorize overwriting a player's phone."""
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
                "submitted", "clone_sent", "restored", "transfer_sent", "transfer_confirmed", "verified")))


def _idle_slot(slots, now, actor):
    """Try eligible idle slots in order without disturbing a non-recoverable role."""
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


def _prepare_restore(t, slot, version):
    # Keep only the paid order. The previous receipt stays pinned until the
    # replacement closes, including a same-account DP upgrade on a paid phone.
    lease = dict(order="dp" + slot.pk.hex, template=slot.template, days=slot.days,
                 price=slot.price, sku=slot.sku)
    if version:
        slot.template = version["template"]
        lease.update(version)
    if slot.device:
        lease.update(assigned=slot.device, expires=slot.expires.isoformat(), submitted=True)
    t.handover["vmos"] = lease
    t.device = slot.device
    t.label = "VMOS · V08 · " + slot.pk.hex[:6]
    update(t)


def allocate(job, offer=None):
    """Called by the single dispatcher. Return False to wait without occupying a thread."""
    version = restore_version()
    if version is None:
        return False
    now = timezone.now()
    t = Tenant.objects.select_for_update().get(pk=job.tenant_id)
    job.tenant = t
    slots = PoolSlot.objects.select_for_update().filter(owner_id=scope(t))
    own = PoolSlot.objects.select_for_update().filter(tenant=t).first()
    minimum = now + timedelta(seconds=DRAIN if job.action == "run" else 1200)
    pinned = job.options.get("sameSlot")
    if not _can_transfer(t):
        raise RecoveryRequired()
    if own and (own.state != "idle" or own.job_id or not own.expires
                or not _closed_assignment(own, t, retiring=own.expires <= minimum)):
        raise RecoveryRequired()
    if not own and (t.device or t.handover.get("vmos")):
        raise RecoveryRequired()
    if pinned and job.action == "link":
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
    else:
        if own:
            own.state, own.tenant = "retired", None
            own.save()
            detach(t)
            job.options["revision"] = t.revision
        slot = _idle_slot(slots, now, job.actor)
        if not slot and t.pool.get("automatic") and t.pool.get("saved"):
            # Only an authenticated worker quote can create a new order. Serialize
            # purchases until assignment, including when two jobs see the last dollar.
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
        _prepare_restore(t, slot, version)
    slot.state, slot.job, slot.tenant = "busy", job, t
    slot.save()
    job.options.update(slot=str(slot.pk), revision=t.revision, rentVmos=not t.device,
                       vmosTransfer=not own or slot.pk != own.pk, vmosDownload=True)
    job.detail.update(phase="check", message="已分配位置，正在核對角色。")
    event = "沿用角色" if not job.options["vmosTransfer"] else "分配位置，須先還原"
    audit(job.actor, "接續原機，禁止新租及還原" if pinned else event, t, slot.pk.hex[:6])
    return True


def refresh_after_probe(rental, installed_code):
    """Convert one verified reuse to a fresh restore after a live DP version check.

    The caller probes the original phone and closes ADB first. Queue admission,
    job authority, handoff and recovery are checked again before retiring its lease.
    The provider restore still goes through Rental.prepare outside the transaction.
    """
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
        # An interrupted VMOS worker never confirmed that ADB closed.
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


def finish(job, t, runner, detail, device):
    """Called after the ADB context has closed, under Dispatch, Tenant and Job locks."""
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
        # Re-quote failed BEFORE any purchase. No automatic replay after submission.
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
        secret = getattr(runner, "pool_secret", None)
        if (not tag or not lease.get("transfer_sent")
                or not t.character and not t.signature and not (saved and t.confirmed_personal_transfer)
                or not saved and (not secret or job.options.get("pendingTag") != secret[0]
                                  or PoolCredential.objects.filter(account_tag=secret[0]).exists())
                or t.signature and not Identity(t.signature).matches(tag.label)
                or any(Identity(raw).matches(tag.label) for raw in Tenant.objects.exclude(pk=t.pk)
                       .exclude(signature=None).values_list("signature", flat=True))):
            verified = False
        else:
            if not saved:
                PoolCredential.objects.create(tenant=t, account_tag=secret[0], sealed=secret[1], lookup_tag=secret[2])
            t.signature, t.enrollee = tag.raw, None
            t.pool["bound"] = True
            prior = t.handover.pop("previous", None)
            if prior and prior.get("device"):
                t.handover.setdefault("retired", []).append(prior["device"])
            audit(job.actor, "已核對角色並加密保存自動引繼授權", t)
    elif linked:
        verified = False
    if not verified:
        quarantine(job)
        reason = detail.get("message") if not success else None
        if not reason:
            reason = "未能核對操作結果或角色，已隔離原機。"
        detail.update(phase="paused", result="stopped" if job.stop else "incomplete",
                      message=reason + " 已暫停管理。")
        return False
    slot.job = None
    slot.receipt = lease
    # Only a verified menu return can move a running task across phones.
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
        # The player requested a run. Only verified binding may release that run.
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
    slot.save()
    t.revision += 1
    t.save()
    return migrate
