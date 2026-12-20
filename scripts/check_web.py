"""Playwright acceptance run against a throwaway FastAPI server. No provider traffic."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4


def portrait(width=540, height=1200):
    """A synthetic portrait JPEG with no phone or player data."""
    import cv2 as cv
    import numpy as np

    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[height // 4:3 * height // 4, width // 6:5 * width // 6] = (54, 167, 234)
    ok, encoded = cv.imencode(".jpg", frame)
    assert ok
    return encoded.tobytes()


def player_worker(cloud):
    """Use real dispatch, state transitions, delivery keys and player authorization."""
    from django.conf import settings
    from django.db import connections, transaction
    from django.utils import timezone
    from portal import dispatch, jobs
    from portal.game import record
    from portal.models import Dispatch, Job
    from portal.tests import synthetic_identity
    from portal.vmos_delivery import Delivery
    from portal.vmos_runtime import Rental
    from portal.vmos_visit import VmosVisit

    credentials = '{"secret":"isolated-browser-only-credentials"}'
    try:
        # Allocation now validates the saved transfer grant before reserving a slot.
        # This synthetic worker never performs OCR. Keep the rest of the real preflight.
        with transaction.atomic(), patch.object(settings, "COMPONENT", "worker"), patch(
                "portal.cloud_vision.reader_available", return_value=True), patch.dict(
                os.environ, DRAPO_COMPONENT="worker", VMOS_CREDENTIALS=credentials,
                OPENROUTER_API_KEY="offline-browser-test"):
            Dispatch.objects.filter(pk=1).update(execution="offline", updated=timezone.now())
            job, = dispatch._claim("offline", 1, offer=cloud.offer())
        t = job.tenant
        rows = Job.objects.filter(pk=job.pk, active=True)

        def update(message="", **changes):
            rows.update(detail=dict(job.detail, **changes, message=message))

        def pause(delay):
            time.sleep(min(.09, delay))

        def next_step():
            update(phase="transfer", transferStep="input")

        def wait_until_stopped():
            for _ in range(300):
                if rows.exclude(stop="").exists():
                    return
                time.sleep(.1)
            raise AssertionError("User stop not received")

        profile = t.profile
        who = SimpleNamespace(stop=cloud.stop, execution=job.execution, job_id=job.pk, action=job.action,
                              new_identity=synthetic_identity(), tenant=t, update=update, activities=None,
                              quests=jobs.catalogue_for(t))
        if job.action == "link":
            rental = Rental(t, who, cloud)
            rental.prepare()
            with patch.object(settings, "COMPONENT", "worker"), patch.dict(os.environ, VMOS_CREDENTIALS=credentials):
                if t.pool:
                    import cv2 as cv
                    received = rental.receive(time.monotonic()+30, pause, next_step)
                    tag = who.new_identity
                    who.new_identity = type(tag)(cv.imencode(".png", cv.flip(tag.label, 1))[1].tobytes())
                else:
                    received = Delivery(t, job.pk, job.execution).receive(time.monotonic()+30, pause, next_step)
            if t.pool:
                expected = "offline-input-changed" if t.signature else "offline-personal-input"
                code = "test-transfer-personal"
            else:
                code, expected = "test-transfer-only", "offline-input-only"
            assert received == [code, expected]
            rental.update(transfer_sent=True)
            visit = SimpleNamespace(rental=rental, runner=who, update=update, pause=pause,
                                    args=SimpleNamespace(vmos_until=time.monotonic()+25))
            if t.pool:
                rental.update(transfer_confirmed=True)
                rental.update(verified=True)
                who.pool_closed = True
            else:
                VmosVisit.confirm_tag(visit, who.new_identity)
            profile = record({}, {"stp": 126, "capacity": 147, "level": 138,
                                  "stones": 374, "gold": 1284579, "bag": 123, "bagLimit": 456}, "device")
            result = "success"
        elif job.action == "run":
            if t.pool:
                assert not job.options["vmosTransfer"]
            update("VMOS 隔離測試", phase="battle", done=1, sent=3, verified=3,
                   events=[{"text": "已完成一輪", "t": 1}, {"text": "Clousd US$99"}])
            wait_until_stopped()
            if t.pool:
                # Keep the simulated handset busy until Chromium has observed the pending removal.
                if rows.filter(stop="stop", tenant__handover__pool__removing=True).exists():
                    until = time.monotonic() + 15
                    while not (settings.STATE / "removal-observed").exists():
                        if time.monotonic() > until:
                            raise AssertionError("Pending account removal was not shown")
                        time.sleep(.05)
                who.pool_closed = True
            result = "stopped"
        elif job.action in ("sync", "events"):
            update(phase="inventory")
            result = "success"
        else:
            raise AssertionError("Unexpected job type")
        jobs.persist(job, who, "end", dict(job.detail, result=result, phase="results",
                                           done=int(job.action == "run"), message="已綁定角色。" if job.action == "link" else "已停止。"),
                     {"state": "leased"}, profile)
        Dispatch.objects.update(execution="")
    finally:
        connections.close_all()


def seed_incidents(tenant, actor):
    """Two completed jobs, one page boundary and one synthetic portrait JPEG."""
    from django.utils import timezone
    from portal.models import Job, ScreenIncident

    wait = dict(model="google/gemini-4-neon", action="wait", outcome="waiting", called=True,
                reason="low_confidence", confidence=.45, elapsed_ms=231, timestamp=timezone.now().isoformat())
    earlier = Job.objects.create(tenant=tenant, actor=actor, action="sync", active=False, result="incomplete")
    ScreenIncident.objects.bulk_create([
        ScreenIncident(job=earlier, phase="home", attempts=1, decisions=[wait]) for _ in range(20)
    ])
    latest = Job.objects.create(tenant=tenant, actor=actor, action="sync", active=False, result="success")
    notice = dict(wait, action="notice", outcome="executed", confidence=.94, elapsed_ms=472, reason="",
                  frame_ids=[41, 43], frame_ages_ms=[625, 0], duplicates=1, span_ms=970,
                  input_tokens=1040, cost=.00004)
    ScreenIncident.objects.create(job=latest, phase="unknown", attempts=2,
                                  decisions=[dict(wait, action="unknown", reason="blocked", outcome="failed", http_status=402,
                                                  provider_code=402, provider_message="可用額度不足"),
                                             notice], screenshot=portrait())


def run(tmp, mode):
    import django
    import uvicorn
    from django.conf import settings
    from django.core.management import call_command
    django.setup()
    from django.contrib.auth.models import User
    from portal import dispatch
    from portal.api import create_app
    from portal.initialize import local_start
    from portal.models import Job, MasterImage, Tenant
    from portal.test_vmos_cloud import Offline, pad

    assert settings.LOCAL and settings.TESTING and not settings.CLOUD
    assert settings.STATE == Path(tmp).resolve()
    assert settings.DATABASES["default"]["ENGINE"].endswith("sqlite3")
    call_command("migrate", interactive=False, verbosity=0)
    admin = User.objects.create_superuser("admin", password=None)
    Tenant.objects.create(name="Staff only", character="Hidden")
    settings.CLOUD = mode == "cloud"
    cloud = Offline()
    invite = ""
    if settings.CLOUD:
        from portal.models import Membership
        from portal.accounts import issue
        from portal.test_onboarding import legacy_grant
        t = Tenant.objects.create(name="Test account", character="Test hero")
        runner = User.objects.create_user("runner", password=None)
        Membership.objects.create(tenant=t, user=runner, operate=True)
        legacy_grant(t, runner, admin, cloud)
        seed_incidents(t, runner)
        assigned = Tenant.objects.create(name="Assigned tenant", character="Legacy hero", enrollee=admin,
                                         provider="clousd", device="fakecloud-example", label="Assigned phone")
        invite = settings.ORIGIN + "/#invite=" + issue(runner)
    futures = []
    with ExitStack() as stack:
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
        stack.enter_context(patch.object(dispatch, "invoke",
                                         side_effect=lambda: futures.append(pool.submit(player_worker, cloud))))
        stack.enter_context(patch.object(dispatch, "vmos_catalogue", side_effect=cloud.catalogue))
        # Simulate a visible, unresolved provider response across several snapshots.
        post = cloud.post

        def delayed(name, **data):
            # A slow browser may spend >10s on login and invitations. The
            # simulated device must be created at order time, like the real one.
            if name == "createMoneyOrder":
                cloud.created = pad("new-" + uuid4().hex)
            if name == "clonePadBackup":
                time.sleep(.7)
            return post(name, **data)

        cloud.post = delayed
        # Only the provider image is synthetic. The real web handler checks
        # assignment, active job and operator access, even during linking.
        seen = set()

        def current_image(tenant, job):
            assert tenant.device and job.tenant_id == tenant.pk
            if job.action == "run" and job.pk not in seen:
                seen.add(job.pk)
                return None
            return portrait(360, 800)

        stack.enter_context(patch("portal.live_preview.current_image", side_effect=current_image))
        port = int(settings.ORIGIN_HOST.split(":")[-1])
        server = uvicorn.Server(uvicorn.Config(create_app(), host="127.0.0.1", port=port, ws="none",
                                               log_level="warning", access_log=False, timeout_graceful_shutdown=2))
        thread = Thread(target=server.run, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started or not thread.is_alive():
                    break
                time.sleep(.02)
            assert server.started
            process = subprocess.run(["node", "scripts/check_web.cjs", mode], timeout=150, text=True,
                                     input=local_start()+"\n"+invite)
        finally:
            server.should_exit = True
            thread.join(6)
        for future in futures:
            future.result(timeout=40)
        process.check_returncode()
        assert not MasterImage.objects.exclude(state="idle", revision=0).exists()
        if settings.CLOUD:
            from portal.models import PoolCredential, PoolSlot
            assert [name for name, _ in cloud.submissions] == ["createMoneyOrder", "clonePadBackup"] * 2 + [
                "clonePadBackup"]  # Rebinding after the password edit reuses the lease.
            slot = PoolSlot.objects.get()
            assert slot.state == "idle" and not slot.tenant_id and not slot.job_id
            removed = Job.objects.get(pk=(settings.STATE / "removal-observed").read_text(),
                                      action="run", tenant__handover__removed=True)
            assert removed.stop == "stop" and removed.result == "stopped"
            assert not PoolCredential.objects.filter(tenant=removed.tenant).exists()
            assigned.refresh_from_db()
            assert not assigned.enabled and assigned.handover.get("removed") and not assigned.members.exists()
            assert not Job.objects.filter(active=True).exists()
            assert not Job.objects.filter(action="credentials").exists()
            assert not Job.objects.filter(action="link").exclude(options={}).exists()
            credentials = list(PoolCredential.objects.select_related("tenant"))
            assert {(c.transfer_code, c.transfer_password) for c in credentials} == {
                ("test-transfer-main", "offline-input-main"),
                ("test-transfer-admin-a", "offline-input-admin-a"),
                ("test-transfer-admin-b", "offline-input-admin-b"),
            }
            assert all(c.grant == c.tenant.pool["grant"] and c.lookup_tag for c in credentials)
            # Inspect live records only. SQLite can retain deleted rows on unused pages.
            from django.db import connection
            record = 'INSERT INTO "' + PoolCredential._meta.db_table + '" '
            for line in connection.connection.iterdump():
                if line.startswith(record):
                    continue
                for secret in ("test-transfer-only", "test-transfer-personal", "offline-input-only",
                               "offline-personal-input", "offline-duplicate-password", "offline-input-changed",
                               "test-transfer-main", "offline-input-main", "test-transfer-admin-", "offline-input-admin-"):
                    assert secret not in line
        else:
            assert not cloud.submissions and not futures


def main():
    import sys
    os.umask(0o077)
    os.chdir(Path(__file__).resolve().parents[1])
    if len(sys.argv) == 1:
        for mode in ("cloud", "local"):
            subprocess.run([sys.executable, "-m", "scripts.check_web", mode], check=True)
        return
    mode, = sys.argv[1:]
    if mode not in ("cloud", "local"):
        raise SystemExit("Choose cloud or local")
    with TemporaryDirectory(prefix="drapo-check-") as tmp:
        (Path(tmp) / "devices.json").write_text(
            '{"adb":[{"serial":"emulator-5540","label":"Test AVD","android_id":"f940b0623c1a3309"}]}'
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        for key in list(os.environ):
            if key.startswith(("CLOUSD_", "VMOS_", "DRAPO_", "GOOGLE_")) or key == "DATABASE_URL":
                del os.environ[key]
        os.environ.update(DRAPO_WEB_STATE=tmp, DRAPO_ORIGIN=f"http://127.0.0.1:{port}",
                          DRAPO_TESTING="1", DRAPO_TRANSFER_LOOKUP_KEY="ab" * 32,
                          DJANGO_SETTINGS_MODULE="portal.settings")
        run(tmp, mode)


if __name__ == "__main__":
    main()
