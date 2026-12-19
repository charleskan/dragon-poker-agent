"""Web-to-worker handoff. PostgreSQL is authoritative across Cloud Run instances.

One dispatcher holds the admission row during transitions, never while waiting on
the API, OCR or the game. No command-line overrides or arbitrary payloads cross
the Cloud Run API. A lost execution is failed closed, not automatically replayed.
"""
from datetime import timedelta
import os
import signal
from threading import Event, Thread
from time import monotonic, sleep

from django.db import close_old_connections, connection, connections, transaction
from django.utils import timezone

from . import pool
from .accounts import allowed
from .http import Problem
from .models import Dispatch, Job, LivePreview, MasterImage, Tenant
from .vmos_access import authorized


GAME_ACTIONS = ("run", "link", "events", "sync")
UPDATE_REQUIRED = "Dragon Poker 需要更新，已暫停新工作。管理員發布新版後即可繼續。"


def _eligible(jobs):
    if MasterImage.blocked():
        return jobs.exclude(tenant__provider="vmos", action__in=GAME_ACTIONS)
    return jobs


def lock():
    return Dispatch.objects.select_for_update().get_or_create(pk=1)[0]


def _master_work():
    return MasterImage.objects.filter(pk=1, state__in=("queued", "running"))


def _clear_catalogue(row):
    # Invalidate the writer's pending flag as well as any cached quote. A slow
    # catalogue request must not republish a template from before the cutover.
    if row.vmos_pending or row.vmos_inventory is not None or row.vmos_at:
        row.vmos_pending, row.vmos_inventory, row.vmos_at = False, None, None
        row.save(update_fields=["vmos_pending", "vmos_inventory", "vmos_at"])


def _interrupt_master(row, execution):
    from . import master
    _clear_catalogue(row)
    master.interrupted(execution)


@transaction.atomic
def fail_pool(pk, execution):
    lock()
    job = Job.objects.filter(pk=pk, active=True, execution=execution).first()
    if job:
        pool.interrupted(job)


def _stop_for_removal(rows):
    return rows.update(active=False, stop="stop", result="stopped", options={}, command="",
                       detail={"phase": "stopped", "message": "已停止工作並移除遊戲帳號。"},
                       updated=timezone.now())


def finish_removal(job):
    """The caller holds Dispatch and a fresh, removing Tenant, in that order."""
    rows = Job.objects.filter(pk=job.pk, tenant_id=job.tenant_id, active=True, execution=job.execution)
    if _stop_for_removal(rows):
        pool.finalize_removals(tenant_id=job.tenant_id)


@transaction.atomic
def fail_nonpool(pk, execution, message, *, phone_state=None):
    """A late worker may only close its own still-active execution."""
    lock()
    rows = Job.objects.filter(pk=pk, active=True, execution=execution).exclude(options__has_key="pool")
    job = rows.first()
    if not job:
        return
    t = Tenant.objects.select_for_update().get(pk=job.tenant_id)
    if t.removing:
        finish_removal(job)
        return
    changed = rows.update(active=False, result="error", options={}, updated=timezone.now(),
                          detail={**job.detail, "message": message})
    if changed and phone_state and job.action in ("sync", "run", "link", "events"):
        t.phone_state = phone_state
        t.save(update_fields=["phone_state"])


def _previews_ready():
    # The Cloud Run job may be upgraded before the new web revision runs migrate.
    return LivePreview._meta.db_table in connection.introspection.table_names()


def _interrupted(row):
    if _master_work().exists():
        _interrupt_master(row, row.execution)
    jobs = Job.objects.filter(active=True)
    for job in jobs.filter(options__has_key="pool").exclude(execution=""):
        pool.interrupted(job)
    # Unclaimed work has caused no remote actions. An interrupted
    # execution with ambiguous inputs must never be automatically replayed.
    jobs = jobs.exclude(options__has_key="pool")
    _stop_for_removal(jobs.filter(tenant_id__in=pool.pending_removals().values("pk")))
    live = jobs.exclude(execution="").exclude(action__in=["preview", "refresh"])
    Tenant.objects.filter(pk__in=live.values("tenant_id")).update(phone_state={"state": "unknown"})
    jobs.update(active=False, result="error", options={}, updated=timezone.now(),
                detail={"message": "雲端工作中斷，沒有重送。請核對原機的電源及連線狀態。"})
    pool.finalize_removals()
    # Keep the same Tenant -> Job -> LivePreview lock order as frame requests.
    if _previews_ready():
        LivePreview.objects.all().delete()
    row.execution = ""
    if row.inventory_pending:
        row.inventory = None
        row.inventory_at = timezone.now()
        row.inventory_pending = False
    if row.vmos_pending:
        row.vmos_inventory = None
        row.vmos_at = timezone.now()
        row.vmos_pending = False
    row.save()


def check_heartbeat():
    if Dispatch.objects.filter(pk=1, updated__lt=timezone.now()-timedelta(minutes=3)).exclude(execution="").exists():
        with transaction.atomic():
            row = lock()
            if row.execution and row.updated < timezone.now() - timedelta(minutes=3):
                _interrupted(row)
    # A previous worker can retire after closing its job but before removing the
    # account. Recheck the dispatcher and exclude active tenants under its lock.
    idle_at = Dispatch.objects.filter(pk=1, execution="").values_list("updated", flat=True).first()
    if idle_at and pool.pending_removals().exists():
        with transaction.atomic():
            if not lock().execution:
                pool.finalize_removals()
    # A Cloud Run execution has a finite lifetime. A later console request
    # reawakens only queued work with no execution, never a submitted order.
    if idle_at and _master_work().exists():
        with transaction.atomic():
            row = lock()
            if not row.execution:
                orphan = _master_work().filter(state="running").first()
                if orphan:
                    _interrupt_master(row, orphan.execution)
        wake()
    elif (idle_at and idle_at < timezone.now()-timedelta(seconds=45)
          and Job.objects.filter(active=True, result="pending", execution="", options__has_key="pool").exists()):
        wake()


def invoke():
    """One authenticated POST to the fixed Job URL. Never retry an ambiguous POST."""
    import google.auth
    from google.auth.transport.requests import Request
    import requests

    target = os.environ["DRAPO_JOB"]
    if target != "drapo-worker":
        raise ValueError("Unexpected job")
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    headers = {}
    url = ("https://run.googleapis.com/v2/projects/drapo-prod-12345/"
           f"locations/asia-northeast1/jobs/{target}:run")
    credentials.before_request(Request(), "POST", url, headers)
    response = requests.post(url, headers=headers, json={}, timeout=(5, 15), allow_redirects=False)
    if response.status_code not in (200, 201, 202) or not response.json().get("name"):
        raise RuntimeError("Cloud Run did not acknowledge dispatch")


def wake():
    with transaction.atomic():
        row = lock()
        if row.execution or not (row.inventory_pending or row.vmos_pending
                                 or _master_work().filter(state="queued", execution="").exists()
                                 or _eligible(Job.objects.filter(active=True, execution="")).exists()):
            return
        row.execution = "starting"
        row.updated = timezone.now()
        start = row.updated
        row.save(update_fields=["execution", "updated"])
    try:
        invoke()
    except Exception:
        with transaction.atomic():
            row = lock()
            if row.execution != "starting" or row.updated != start:
                # The worker already acquired the lease before the HTTP reply.
                return
            _interrupted(row)
        raise Problem("未能啟動雲端工作，請核對 Cloud Run Job。", 503) from None


def devices():
    """Request filtered inventory through the worker. Never expose the API key to web."""
    check_heartbeat()
    with transaction.atomic():
        row = lock()
        if row.inventory_at and row.inventory is not None and row.inventory_at > timezone.now()-timedelta(seconds=20):
            return row.inventory
        row.inventory_pending = True
        row.save(update_fields=["inventory_pending"])
    wake()
    until = monotonic() + 45
    while monotonic() < until:
        sleep(1)
        row = Dispatch.objects.get(pk=1)
        if not row.inventory_pending:
            if row.inventory is None:
                raise Problem("雲端未能讀取 Clousd 手機清單。", 502)
            return row.inventory
    raise Problem("雲端工作仍在啟動，請稍後再查看手機清單。", 503)


def vmos_catalogue():
    """The two provider caches and failure signals cannot satisfy each other's requests."""
    check_heartbeat()
    with transaction.atomic():
        row = lock()
        if MasterImage.blocked():
            raise Problem(UPDATE_REQUIRED, 409)
        if _master_work().exists():
            raise Problem("母機備份正在更新，請完成後再查看 VMOS 庫存。", 409)
        if (row.vmos_inventory is not None and row.vmos_at and
                row.vmos_at > timezone.now() - timedelta(seconds=20)):
            return row.vmos_inventory
        row.vmos_pending = True
        row.save(update_fields=["vmos_pending"])
    wake()
    until = monotonic() + 65
    while monotonic() < until:
        sleep(1)
        row = Dispatch.objects.get(pk=1)
        if not row.vmos_pending:
            if row.vmos_inventory is None or _master_work().exists():
                raise Problem("未能讀取 VMOSCloud，沒有租機。請核對 Worker 的 VMOS 設定。", 502)
            return row.vmos_inventory
    raise Problem("仍在核對 VMOS 庫存，請稍後再試。", 503)


def read_vmos(execution):
    from .vmos_runtime import Client

    try:
        try:
            client = Client.worker()
            result = client.catalogue()
        except Exception:
            result = None
        Dispatch.objects.filter(pk=1, execution=execution, vmos_pending=True).update(
            vmos_inventory=result, vmos_pending=False, vmos_at=timezone.now())
    finally:
        connections.close_all()


def read_inventory():
    from drapo.device import Clousd, api_key

    try:
        rows = Clousd(api_key()).devices()
        # Omit provider metadata, network details, session URLs and any credentials.
        return [{k: r[k] for k in ("name", "label", "kind", "state", "stored") if k in r}
                for r in rows]
    except Exception:
        return None


def stop(job_id, how):
    rows = Job.objects.filter(pk=job_id, active=True)
    if how not in ("finish", "stop"):
        return False
    with transaction.atomic():
        lock()
        job = rows.select_for_update().first()
        if not job or how == "finish" and (job.action != "run" or job.stop):
            return False
        job.stop = how
        if job.options.get("pool") and job.execution == "":
            if job.action == "credentials":
                pool.clear_pending_lookup(Tenant.objects.select_for_update().get(pk=job.tenant_id))
            job.active, job.result, job.options = False, "stopped", {}
            job.detail.update(message="已取消排隊。", phase="stopped")
            job.save()
            return True
        # Revoke open challenges in this transaction, even if the worker is lost.
        if job.action in ("link", "credentials"):
            job.options.pop("transfer", None)
            job.options.pop("roleCheck", None)
        job.save(update_fields=["stop", "options", "updated"])
        return True


def _can_start(job):
    t = job.tenant
    if (job.stop or t.removing or not job.actor or not job.actor.is_active or t.provider not in ("clousd", "vmos")
            or t.revision != job.options.get("revision")):
        return False
    if t.pool:
        # A queued job from the previous release predates automatic rentals.
        if not t.pool.get("automatic"):
            return False
        return pool.granted(t, job)
    if t.provider == "vmos":
        lease = t.handover.get("vmos")
        if not lease or job.options.get("rentVmos", False) is not (job.action == "link" and t.vmos_setup == "new"):
            return False
        if not authorized(job, t):
            return False
        if job.action == "link" and "grant" in lease:
            return (job.options.get("vmosTransfer") is (not lease.get("transfer_sent"))
                    and job.options.get("vmosDownload") is (not lease.get("download_sent")))
        return True
    if job.action == "link":
        return bool(t.enabled and job.actor.is_superuser and t.reserved and t.enrollee_id == job.actor_id)
    return allowed(job.actor, t)


def _pooled_run(job):
    return bool(job.tenant.pool) and (job.action == "run" or job.options.get("afterLink") is True)


def _prepare_pooled_run(job):
    """Check the stage, vision service and role before reserving a paid slot."""
    from .cloud_vision import prepare
    from .jobs import validate_choice

    validate_choice(job.tenant, job.detail, live=True)
    try:
        # An initial link has no signature until the separate bind succeeds.
        if job.action == "run" and not job.tenant.signature:
            raise ValueError
        prepare(job.tenant)
    except (TypeError, ValueError):
        raise Problem("未能核對角色，沒有分配手機。") from None


def _claim(execution, capacity, exclude=(), *, offer=None):
    claimed = []
    if not capacity:
        return claimed
    available = Job.objects.filter(execution="", active=True, result="pending").exclude(pk__in=exclude)
    for job in _eligible(available).select_for_update(of=("self",)).select_related("tenant", "actor").order_by("created"):
        if job.action == "credentials" or not _can_start(job):
            if job.action == "credentials":  # Unclaimed save from the previous release.
                pool.clear_pending_lookup(Tenant.objects.select_for_update().get(pk=job.tenant_id))
            job.active = False
            job.result = "stopped"
            job.options = {}
            job.detail["message"] = "已取消或授權已變更，未啟動手機。"
        else:
            if job.tenant.pool:
                try:
                    if _pooled_run(job):
                        _prepare_pooled_run(job)
                except Problem as problem:
                    job.active, job.options, job.result = False, {}, "incomplete"
                    job.detail["message"] = problem.message
                    job.save()
                    continue
                try:
                    with transaction.atomic():
                        if not pool.allocate(job, offer):
                            continue
                except pool.RecoveryRequired as problem:
                    job.active, job.options, job.result = False, {}, "incomplete"
                    job.detail.update(phase="paused", message=problem.message)
                    job.save()
                    continue
                except Problem:
                    pool.interrupted(job)
                    continue
            job.execution = execution
            job.result = "running"
            claimed.append(job)
            capacity -= 1
        job.save(update_fields=["active", "execution", "result", "detail", "options", "updated"])
        if not job.active and job.tenant.removing:
            pool.finalize_removals(tenant_id=job.tenant_id)
        if not capacity:
            break
    return claimed


def _launch(job):
    from .jobs import Runner, execute, validate_choice
    from .cloud_vision import prepare

    opts = job.options
    try:
        if job.action not in ("refresh", "preview") and not _pooled_run(job):
            prepare(job.tenant)
        choice = {k: job.detail[k] for k in ("id", "count", "sp")}
        if job.action in ("run", "preview"):
            choice = validate_choice(job.tenant, job.detail, live=job.action == "run")
        runner = Runner(job.tenant, job.action, opts["resources"], opts["restart"])
        runner.job_id = job.pk
        runner.actor_id = job.actor_id
        runner.execution = job.execution
        runner.same_slot = opts.get("sameSlot")
        runner.upgrade = opts.get("upgrade") is True
        runner.run_after_link = opts.get("afterLink") is True
        runner.vmos_transfer = opts.get("vmosTransfer") is True
        runner.vmos_download = opts.get("vmosDownload") is True
        if not Job.objects.filter(pk=job.pk, active=True, execution=job.execution, stop="").exists():
            raise Problem("已取消工作。")
        thread = Thread(target=execute, args=(job, runner, choice), name="Drapo cloud job")
        thread.start()
        return runner, thread
    except Exception as error:
        reason = error.message if isinstance(error, Problem) else "未能載入雲端工作，沒有開機。"
        if opts.get("pool"):
            fail_pool(job.pk, job.execution)
            return None
        fail_nonpool(job.pk, job.execution, reason)
        return None


def _commands(active, execution, *, previews=True):
    # Only the coordinator polls PostgreSQL. No database round trip on the frame path.
    rows = Job.objects.filter(pk__in=active, execution=execution, active=True)
    blocked = MasterImage.blocked()
    now = timezone.now()
    extra = ("livepreview__scope", "livepreview__until") if previews else ()
    for pk, stop_request, command, action, provider, *viewer in rows.values_list(
            "pk", "stop", "command", "action", "tenant__provider", *extra):
        runner, _ = active[pk]
        if stop_request == "stop":
            runner.stop.set()
        elif stop_request == "finish" or (blocked and provider == "vmos" and action == "run"):
            runner.finish.set()
        if previews:
            scope, until = viewer
            feed = getattr(runner, "live_feed", None)
            if feed is not None:
                feed.watch(None if stop_request else scope, until)
            if until and (until <= now or stop_request):
                LivePreview.objects.filter(job_id=pk, until=until).delete()
        if command and not stop_request and rows.filter(pk=pk, command=command, stop="").update(command=""):
            {"home": runner.ready, "store": runner.store_requested, "resume": runner.play_resume}[command].set()


def _master_tick(row, worker, *, draining):
    """Return whether to pause admissions and whether to start the update.

    Holds Dispatch. A claimed update without a live thread is never replayed.
    Only the queued state can cross the claim boundary.
    """
    image = _master_work().select_for_update().first()
    if not image:
        return worker is not None, False
    _clear_catalogue(row)
    if image.state == "running":
        if worker is None or image.execution != row.execution:
            _interrupt_master(row, image.execution)
        return True, False
    if worker is not None or draining:
        return True, False
    # A queued game (including a migrated leg) is not using a handset.
    if Job.objects.filter(active=True).exclude(execution="").exclude(action="credentials").exists():
        return True, False
    image.state, image.execution, image.step = "running", row.execution, "verify"
    image.revision += 1
    image.save(update_fields=["state", "execution", "step", "revision", "updated"])
    if not image.actor or not image.actor.is_active or not image.actor.is_superuser:
        _interrupt_master(row, row.execution)
        return True, False
    return True, True


def _run_master(execution, stop):
    try:
        from . import master
        master.run(execution, stop)
    except Exception:
        # The coordinator handles a thread that exits without a terminal state.
        # Provider exceptions may contain private request data.
        pass
    finally:
        connections.close_all()


def serve(execution, shutdown, *, pause=1):
    if not execution or execution == "starting":
        raise ValueError("Missing execution ID")
    with transaction.atomic():
        row = lock()
        if row.execution != "starting":
            return
        row.execution = execution
        row.updated = timezone.now()
        row.save(update_fields=["execution", "updated"])
    active = {}
    catalogue = None
    updater = None
    update_stop = Event()
    until = monotonic() + 21600 - 120  # reserve cleanup time before Cloud Run SIGTERM
    try:
        from . import game_memory, screen_log
        screen_log.purge_expired()
        if game_memory.ready():
            game_memory.purge_expired(timezone.now())
        previews = _previews_ready()
        if previews:
            LivePreview.objects.filter(until__lte=timezone.now()).delete()
        while not shutdown.is_set() and monotonic() < until:
            close_old_connections()
            for pk, (_, thread) in list(active.items()):
                if not thread.is_alive():
                    del active[pk]
                    if previews:
                        LivePreview.objects.filter(job_id=pk).delete()
                    # A runner may fail outside normal error handling. Never reclaim its work.
                    leftover = Job.objects.filter(pk=pk, active=True, execution=execution).first()
                    if not leftover:
                        continue
                    if leftover.options.get("pool"):
                        fail_pool(pk, execution)
                    else:
                        fail_nonpool(pk, execution, "工作意外結束，請核對手機電源狀態。")
            with transaction.atomic():
                row = lock()
                if row.execution != execution:
                    return
                if updater and not updater.is_alive():
                    updater = None
                maintenance, start_update = _master_tick(
                    row, updater, draining=bool(active) or bool(catalogue and catalogue.is_alive()))
                now = timezone.now()
                fresh = row.vmos_at and row.vmos_at > now - timedelta(seconds=45)
                offer = (row.vmos_inventory or {}).get("offer") if fresh else None
                capacity = 0 if maintenance else max(0, 4-len(active))
                pending = _claim(execution, capacity, tuple(active), offer=offer)
                inventory = row.inventory_pending
                waiting = not maintenance and not MasterImage.blocked() and Job.objects.filter(
                    active=True, execution="", result="pending", options__has_key="pool", detail__phase="waiting").exists()
                if waiting and not fresh and not row.vmos_pending:
                    row.vmos_pending = True
                    row.save(update_fields=["vmos_pending"])
                vmos = row.vmos_pending and not maintenance
                if not maintenance and not waiting and not pending and not inventory and not active and not vmos:
                    # Drain pending account removals before retiring the dispatcher.
                    pool.finalize_removals()
                    row.execution = ""
                    row.save(update_fields=["execution"])
                    return
                if row.updated < timezone.now() - timedelta(seconds=10):
                    row.updated = timezone.now()
                    row.save(update_fields=["updated"])
                    if not previews:
                        previews = _previews_ready()
            if start_update and not shutdown.is_set():
                update_stop = Event()
                try:
                    updater = Thread(target=_run_master, args=(execution, update_stop), name="VMOS master update")
                    updater.start()
                except Exception:
                    # The next locked tick, or shutdown, will close this claim.
                    updater = None
            for job in pending:
                if shutdown.is_set():
                    break
                entry = _launch(job)
                if entry:
                    active[job.pk] = entry
            if active:
                _commands(active, execution, previews=previews)
            if vmos and (catalogue is None or not catalogue.is_alive()):
                # Slow inventory HTTP calls must not delay job cancellation or heartbeats.
                catalogue = Thread(target=read_vmos, args=(execution,), name="VMOS inventory")
                catalogue.start()
            if inventory:
                Dispatch.objects.filter(pk=1, execution=execution).update(
                    inventory=read_inventory(), inventory_pending=False, inventory_at=timezone.now())
            shutdown.wait(pause if maintenance or active or vmos or inventory else min(8, pause*8))
    finally:
        if updater and updater.is_alive():
            update_stop.set()
        for runner, _ in active.values():
            runner.stop.set()
        if updater:
            updater.join()
        for _, thread in active.values():
            thread.join()
        if catalogue:
            catalogue.join()
        with transaction.atomic():
            row = lock()
            if row.execution == execution:
                _interrupted(row)
        connections.close_all()


def main():
    shutdown = Event()
    signal.signal(signal.SIGTERM, lambda *_: shutdown.set())
    serve(os.environ["CLOUD_RUN_EXECUTION"], shutdown)
