"""New Clousd reservations, paid request boundary and Play handoff. No live phones."""

import asyncio
from contextlib import nullcontext
from pathlib import Path
import sys
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch
from uuid import UUID

import requests
from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase, TransactionTestCase, SimpleTestCase, override_settings

from drapo.device import Clousd, CreationRefused, PACKAGE
from drapo.quests import CATALOGUE
from drapo.registration import Unrecognized
from scripts.play_session import PLAY
from . import jobs
from .game import stamp
from .imports import available
from .models import Job, Membership, Tenant
from .providers import OnDemand
from .provision import FirstBoot, SetupError
from .sync import Visit
from .tests import fixtures, url, send, launch_data, synthetic_identity

LABEL = "Drapo JP " + "1" * 16
TOKEN = "c" * 32


def reserve(test):
    data = dict(owner=test.u.pk, provider="clousd", device="new", revision=test.t.revision)
    result = send(test.admin, url(test.t, "reserve"), data)
    test.assertEqual(result.status_code, 200, result.content)
    test.t.refresh_from_db()


class CreationTransportTests(SimpleTestCase):
    def test_one_request_with_stable_key_and_no_origin(self):
        account = Clousd("example")
        account.http.request = Mock(return_value=Mock(status_code=202, json=lambda: {"name": "new-id"}))
        self.assertEqual(account.create_jp_phone(LABEL, TOKEN)["name"], "new-id")
        account.http.request.assert_called_once()
        args, kwargs = account.http.request.call_args
        self.assertEqual(args, ("POST", "https://api.clousd.com/v1/devices"))
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["headers"], {"Idempotency-Key": "drapo-" + TOKEN})
        self.assertEqual(
            kwargs["json"],
            dict(
                kind="cloud",
                android="14",
                label=LABEL,
                network={"type": "residential", "country": "JP"},
                region="JP",
                burner=False,
                idempotency_key="drapo-" + TOKEN,
            ),
        )
        with self.assertRaises(ValueError):
            account.create_jp_phone("someone else's phone", TOKEN)
        account.http.request.assert_called_once()

    def test_no_automatic_retry_or_topup(self):
        for error in (402, 403, 409, 502, None):
            with self.subTest(error=error):
                account = Clousd("example")
                account.http.request = Mock(return_value=Mock(status_code=error, json=lambda: {}))
                if error is None:
                    account.http.request.side_effect = requests.Timeout()
                with self.assertRaises((RuntimeError, requests.Timeout)) as raised:
                    account.create_jp_phone(LABEL, TOKEN)
                self.assertEqual(isinstance(raised.exception, CreationRefused), error in (402, 403))
                account.http.request.assert_called_once()


class ReservationTests(TestCase):
    def setUp(self):
        fixtures(self)
        self.data = dict(owner=self.u.pk, provider="clousd", device="new", revision=1)

    @patch("portal.imports.api_key", side_effect=AssertionError("Reservation touched the provider"))
    def test_no_phone_or_payment_on_reservation(self, key):
        self.assertEqual(send(self.client, url(self.t, "reserve"), self.data).status_code, 403)
        self.assertEqual(send(self.admin, url(self.other, "reserve"), self.data).status_code, 403)
        for changed in (
            dict(provider="adb"),
            dict(replace=True),
            dict(release=True),
            dict(password="never"),
        ):
            self.assertEqual(
                send(self.admin, url(self.t, "reserve"), {**self.data, **changed}).status_code, 400
            )
        reserve(self)
        self.assertTrue(self.t.reserved and self.t.can_release)
        self.assertIsNone(self.t.device)
        self.assertRegex(self.t.label, r"^Drapo JP [a-f0-9]{16}$")
        key.assert_not_called()
        self.assertFalse(Job.objects.exists())
        for client, can in ((self.client, True), (self.admin, False)):
            details = client.get(url(self.t)).json()
            self.assertEqual(details["cloudSetup"], "new")
            self.assertTrue(details["managedPlay"])
            if client is self.admin:
                self.assertEqual(details["setupLabel"], self.t.label)
            else:
                self.assertNotIn(self.t.label, str(details))
            self.assertEqual(details["canLink"], can)
            self.assertNotIn(self.t.handover["cloud_key"], str(details))
        viewer = User.objects.create_user("reader")
        Membership.objects.create(user=viewer, tenant=self.t)
        self.client.force_login(viewer)
        self.assertNotIn(self.t.label, self.client.get(url(self.t)).content.decode())
        self.assertNotIn("cloudSetup", self.client.get(url(self.t)).json())
        self.assertEqual(
            send(
                self.admin, url(self.t, "reserve"), dict(self.data, revision=self.t.revision)
            ).status_code,
            409,
        )
        self.assertEqual(
            send(
                self.admin, url(self.t, "reserve"), dict(revision=self.t.revision, release=True)
            ).status_code,
            200,
        )
        self.t.refresh_from_db()
        self.assertFalse(self.t.reserved or self.t.label or self.t.handover or self.t.enrollee)

    def test_different_tenants_get_independent_reservations(self):
        reserve(self)
        self.assertEqual(
            send(
                self.admin, url(self.other, "reserve"), dict(self.data, owner=self.owner.pk)
            ).status_code,
            200,
        )
        self.other.refresh_from_db()
        self.assertNotEqual(self.other.label, self.t.label)
        self.assertNotEqual(self.other.handover["cloud_key"], self.t.handover["cloud_key"])
        self.assertIsNone(self.other.device)
        rows = [
            dict(name="pending", label=self.t.label, state="stopped", stored=True),
            dict(name="other", label=self.other.label, state="stopped", stored=True),
            dict(name="free", label="Free", state="stopped", stored=True),
        ]
        with override_settings(TESTING=False), patch(
            "portal.imports.api_key", return_value="mock"
        ), patch("portal.imports.Clousd") as api:
            api.return_value.devices.return_value = rows
            self.assertEqual(list(available().values()), [("free", "Free")])

    def test_cannot_replace_original_or_create_for_an_enrolled_account(self):
        self.t.original = True
        self.t.device = "original"
        self.t.signature = synthetic_identity().raw
        self.t.save()
        for replace in (False, True):
            self.assertIn(
                send(self.admin, url(self.t, "reserve"), dict(self.data, replace=replace)).status_code,
                (400, 409),
            )
        self.t.refresh_from_db()
        self.assertEqual(self.t.device, "original")
        self.assertFalse(self.t.reserved)

    def test_explicit_operator_grant_is_local_to_this_tenant(self):
        request = url(self.other, "reserve")
        data = dict(self.data, grantOperator=True)
        self.assertEqual(send(self.client, request, data).status_code, 403)
        self.assertEqual(send(self.admin, request, dict(data, grantOperator=1)).status_code, 400)
        self.assertEqual(send(self.admin, request, self.data).status_code, 403)
        self.assertFalse(Membership.objects.filter(tenant=self.other).exists())
        self.assertEqual(send(self.admin, request, data).status_code, 200)
        self.assertTrue(Membership.objects.get(tenant=self.other, user=self.u).operate)
        self.assertTrue(self.client.get(url(self.other)).json()["canLink"])
        self.grant.refresh_from_db()
        self.assertTrue(self.grant.operate)
        self.assertFalse(Job.objects.exists())

    def test_reservation_cannot_elevate_viewers_or_restore_disabled_users(self):
        request = url(self.other, "reserve")
        viewer = Membership.objects.create(user=self.u, tenant=self.other, operate=False)
        data = dict(self.data, grantOperator=True)
        self.assertEqual(send(self.admin, request, data).status_code, 409)
        viewer.refresh_from_db()
        self.assertFalse(viewer.operate)
        viewer.delete()
        self.u.is_active = False
        self.u.save()
        self.assertEqual(send(self.admin, request, data).status_code, 409)
        self.assertFalse(Membership.objects.filter(tenant=self.other).exists())
        self.other.refresh_from_db()
        self.assertFalse(self.other.reserved)

    def test_only_holder_with_both_explicit_confirmations(self):
        reserve(self)
        data = launch_data(self.t, "link", confirmed=True, createCloud=True)
        launch = url(self.t, "launch")
        self.assertEqual(send(self.admin, launch, data).status_code, 403)
        for invalid in (
            {"createCloud": False},
            {"createCloud": 1},
            {"confirmed": False},
            {"provider": "clousd"},
            {"password": "never"},
            {"action": "preview"},
            {"knownResources": True},
            {"codexRecovery": True},
        ):
            self.assertIn(send(self.client, launch, {**data, **invalid}).status_code, (400, 403, 409))
        self.assertEqual(
            send(self.client, launch, launch_data(self.t, "link", confirmed=True)).status_code, 400
        )
        self.assertFalse(Job.objects.exists())


class Cloud:
    """Only a tiny set of provider requests is legal during these tests."""

    def __init__(self):
        self.prior = dict(name="original", label="Enrolled", state="stopped", stored=True, android="14")
        self.rows = [self.prior]
        self.bal = 330
        self.android = ["14"]
        self.requests = []
        self.after_create = None
        self.created = []
        self.stopped = []
        self.actions = []
        self.store = None

    def request(self, account, method, path, payload=None):
        if account.http.headers.get("Authorization") != "Bearer example":
            raise AssertionError("Unexpected Clousd account")
        self.requests.append((method, path))
        if self.store and account.name == "new-id" and path.startswith(account.path + "/"):
            return self.store.call(method, path, payload)
        if method == "GET":
            if path == "/balance":
                return dict(balance_cents=self.bal, balance=f"${self.bal/100:.2f}")
            if path == "/android":
                return dict(android=self.android)
            if path == "/devices":
                return dict(devices=list(self.rows))
            if path == account.path and account.name.startswith("new-"):
                return dict(device=next(row for row in self.rows if row["name"] == account.name))
        if method == "POST" and path == "/devices":
            self.created.append(payload)
            if self.after_create:
                return self.after_create(payload)
            return self.accept(payload)
        if method == "POST" and path == "/devices/new-id/action":
            self.actions.append(payload)
            if payload["op"] == "installed":
                return {"packages": [PLAY]}
            if payload["op"] == "intent":
                return {"ok": True}
        raise AssertionError((method, path))

    def accept(self, payload, name="new-id"):
        row = dict(name=name, label=payload["label"], state="running", android="14", stored=False)
        self.rows.append(row)
        return dict(name=name, kind="cloud", android="14", state="starting")

    def stop_owned(self, phone, *, unsettled=False):
        self.stopped.append((phone.name, unsettled))
        if not phone.name.startswith("new-"):
            raise AssertionError("Attempted to stop an unrelated phone")
        row = next(row for row in self.rows if row["name"] == phone.name)
        row["state"] = "stopped"

    def install(self, test):
        # LocalScreens exercises the real menu calibration against private captures.
        self.base = test.enterContext(patch("portal.provision.known_route", autospec=True))
        self.select = test.enterContext(patch("portal.provision.select_route", autospec=True))
        for ctx in (
            patch("requests.Session.request", side_effect=AssertionError("No external traffic")),
            patch("portal.providers.api_key", return_value="example"),
            patch.object(Clousd, "call", autospec=True, side_effect=self.request),
            patch.object(Clousd, "stop_owned", autospec=True, side_effect=self.stop_owned),
        ):
            ctx.start()
            test.addCleanup(ctx.stop)


class FirstBootTests(TestCase):
    def setUp(self):
        fixtures(self)
        self.other.original = True
        self.other.device = "original"
        self.other.save()
        reserve(self)
        self.cloud = Cloud()
        self.cloud.install(self)
        job = Job.objects.create(tenant=self.t, actor=self.u, action="link")
        self.runner = Mock(action="link", job_id=job.pk, stop=Event())
        self.args = SimpleNamespace(
            route=Path("private/pve"),
            quest="grass",
            quest_entry=CATALOGUE["grass"],
            inspect_account=AsyncMock(return_value=1),
        )

    def boot(self):
        return FirstBoot(self.t, self.runner, "example").run(self.args)

    def test_invalid_calibration_prevents_all_cloud_requests(self):
        self.cloud.select.side_effect = ValueError("Calibration mismatch")
        with self.assertRaisesRegex(ValueError, "Calibration mismatch"):
            self.boot()
        self.assertFalse(self.cloud.requests)
        self.args.inspect_account.assert_not_awaited()
        self.cloud.base.assert_called_once_with(self.args.route, "local")
        self.cloud.select.assert_called_once_with(
            self.cloud.base.return_value, self.args.quest, entry=self.args.quest_entry
        )

    def test_create_once_store_id_then_retry_ordinary_lease(self):
        def committed(payload):
            stored = Tenant.objects.get(pk=self.t.pk)
            self.assertEqual(stored.cloud_setup, "locate")
            self.assertFalse(stored.can_release)
            self.assertEqual(payload["label"], stored.label)
            return self.cloud.accept(payload)

        self.cloud.after_create = committed
        self.assertEqual(self.boot(), 1)
        self.args.inspect_account.assert_awaited_once()
        self.t.refresh_from_db()
        self.assertEqual(self.t.device, "new-id")
        self.assertEqual(self.t.cloud_setup, "assigned")
        self.assertFalse(self.t.can_release)
        self.assertEqual(self.cloud.stopped, [("new-id", False)])
        self.assertNotIn(("POST", "/devices/new-id/start"), self.cloud.requests)
        self.assertEqual(self.runner.initial_balance, 330)
        with patch("portal.providers.session", return_value=1) as reuse:
            OnDemand(self.t, self.runner).run(self.args, self.runner.stop)
            self.assertEqual(reuse.call_args.args[0].name, "new-id")
        self.assertEqual(len(self.cloud.created), 1)
        self.assertEqual(self.cloud.prior["state"], "stopped")

    def test_rejection_and_preflight_never_lease_other_phones(self):
        self.cloud.bal = 0
        with self.assertRaisesRegex(SetupError, "餘額不足"):
            self.boot()
        self.cloud.bal = 1
        self.cloud.android = ["13"]
        with self.assertRaisesRegex(SetupError, "Android"):
            self.boot()
        self.cloud.android = ["14"]
        self.cloud.prior["label"] = self.t.label
        with self.assertRaisesRegex(SetupError, "同名"):
            self.boot()
        self.cloud.prior["label"] = "Enrolled"
        self.assertEqual(self.cloud.created, [])
        self.cloud.after_create = Mock(side_effect=CreationRefused(402))
        with self.assertRaisesRegex(SetupError, "402"):
            self.boot()
        self.t.refresh_from_db()
        self.assertTrue(self.t.can_release)
        self.assertEqual(self.t.cloud_setup, "new")
        self.assertEqual(self.cloud.stopped, [])

    def test_lost_reply_recovers_by_exact_reservation(self):
        def lost(payload):
            self.cloud.accept(payload)
            raise requests.Timeout()

        self.cloud.after_create = lost
        self.assertEqual(self.boot(), 1)
        self.assertEqual(len(self.cloud.created), 1)
        self.assertEqual(self.cloud.stopped, [("new-id", False)])

    @patch("portal.provision.time.sleep")
    def test_unconfirmed_result_never_reposts_and_can_resume_later(self, sleep):
        self.cloud.after_create = Mock(side_effect=requests.Timeout)
        for _ in range(2):
            with self.assertRaisesRegex(SetupError, "未能確定"):
                self.boot()
            self.t.refresh_from_db()
            self.assertEqual(self.t.cloud_setup, "locate")
            self.assertFalse(self.t.can_release)
        self.cloud.accept(self.cloud.created[0])
        with self.assertRaisesRegex(SetupError, "正在使用"):
            self.boot()
        self.cloud.rows[-1]["state"] = "stopped"
        with patch("portal.provision.session", return_value=1) as lease:
            self.assertEqual(self.boot(), 1)
            self.assertEqual(lease.call_args.args[0].name, "new-id")
        self.assertEqual(len(self.cloud.created), 1)
        self.assertEqual(self.t.device, "new-id")
        self.assertEqual(self.cloud.stopped, [])

    @patch("portal.provision.time.sleep")
    def test_wrong_or_reserved_device_never_receives_commands(self, sleep):
        self.cloud.after_create = Mock(return_value={"name": "original"})
        with self.assertRaises(SetupError):
            self.boot()
        self.cloud.prior["label"] = self.t.label
        with self.assertRaises(SetupError):
            self.boot()
        self.assertEqual(self.cloud.stopped, [])
        self.assertFalse(self.t.device)
        self.args.inspect_account.assert_not_awaited()
        self.assertEqual(len(self.cloud.created), 1)

    def test_stop_after_creation_still_shuts_down_unsettled_phone(self):
        def stop_early(payload):
            self.runner.stop.set()
            return self.cloud.accept(payload)

        self.cloud.after_create = stop_early
        self.assertEqual(self.boot(), 0)
        self.assertEqual(self.cloud.stopped, [("new-id", True)])
        self.assertEqual(self.t.device, "new-id")
        self.args.inspect_account.assert_not_awaited()

    def test_revoked_operator_before_create(self):
        self.grant.delete()
        with self.assertRaises(SetupError):
            self.boot()
        self.assertFalse(self.cloud.created)

    def test_expired_handoff_preserves_phone_and_stops(self):
        self.args.inspect_account.side_effect = Unrecognized("timeout")
        with self.assertRaises(Unrecognized):
            self.boot()
        self.assertEqual(self.cloud.stopped, [("new-id", False)])
        self.t.refresh_from_db()
        self.assertEqual(self.t.cloud_setup, "assigned")
        self.assertFalse(self.t.signature)


class InstallTests(SimpleTestCase):
    def setUp(self):
        self.install = Mock()
        self.visit = Visit(None, Mock(), enrol=Event(), cloud_setup=True, installation=self.install)
        self.visit.phone = Mock(path="/devices/new-id")
        self.visit.cancel = self.visit.guard = Event()
        self.visit.pause = Mock()
        self.phone = self.visit.phone

    def test_play_store_then_game_only_when_play_is_foreground(self):
        self.phone.call.side_effect = [
            {"packages": [PLAY]},
            {"ok": True},
            {"packages": [PLAY]},
            {"packages": [PACKAGE, PLAY]},
            {"data": {"foreground": True}},
        ]
        self.assertTrue(self.visit.start_handoff())
        self.assertFalse(self.visit.installed_during_handoff())
        self.assertTrue(self.visit.installed_during_handoff())
        self.assertEqual(self.install.call_args_list, [call(True), call(False)])
        self.assertEqual(
            self.phone.call.call_args_list[1],
            call(
                "POST",
                self.phone.path + "/action",
                {
                    "op": "intent",
                    "intent": {
                        "package": PLAY,
                        "action": "android.intent.action.VIEW",
                        "data": "market://details?id=" + PACKAGE,
                    },
                },
            ),
        )
        self.assertEqual(
            self.phone.call.call_args_list[-1],
            call("POST", self.phone.path + "/action", {"op": "app_info", "package": PLAY}),
        )
        self.phone.act.assert_called_once_with({"op": "open_app", "package": PACKAGE})
        self.phone.observe.assert_not_called()

    def test_preinstalled_game_skips_store(self):
        self.phone.call.return_value = {"packages": [PACKAGE]}
        self.assertFalse(self.visit.start_handoff())
        self.phone.call.assert_called_once_with("POST", self.phone.path + "/action", {"op": "installed"})
        self.phone.act.assert_called_once_with({"op": "open_app", "package": PACKAGE})
        self.install.assert_not_called()

    def test_does_not_interrupt_sign_in_or_record_images(self):
        self.phone.call.side_effect = [
            OSError(),
            OSError(),
            {"packages": [PACKAGE]},
            {"data": {"foreground": False}},
        ]
        self.assertTrue(self.visit.start_handoff())
        self.assertIn("搜尋", self.visit.update.call_args.args[0])
        self.assertTrue(self.visit.installed_during_handoff())
        self.phone.act.assert_not_called()
        self.phone.observe.assert_not_called()
        self.assertEqual(self.visit.images, [])

    def test_stop_before_store_or_after_confirm_skips_commands(self):
        self.visit.enrol.set()
        self.assertFalse(self.visit.installed_during_handoff())
        self.visit.guard.set()
        with self.assertRaises(Unrecognized):
            self.visit.start_handoff()
        self.phone.call.assert_not_called()
        self.phone.act.assert_not_called()


class CloudJobTests(TransactionTestCase):
    """Submit through Django and the job threads with a closed, simulated transport."""

    def setUp(self):
        fixtures(self)
        self.t.character = "Sora"
        self.t.save()
        self.cloud = Cloud()
        self.cloud.install(self)
        reserve(self)
        for client in (self.admin, self.client):
            client.defaults["HTTP_HOST"] = settings.ORIGIN_HOST
        for ctx in (
            patch("portal.jobs.keep_awake", new=nullcontext),
            patch("portal.jobs.READER", new=Path(sys.executable)),
            patch("portal.play_account.state", return_value="ready"),
            override_settings(TESTING=False),
        ):
            self.enterContext(ctx)

    def tearDown(self):
        for runner, thread in list(jobs.registry.values()):
            runner.stop.set()
            runner.ready.set()
            thread.join(8)

    def wait(self, jid, done=False, step=None):
        until = time.monotonic() + 10
        while time.monotonic() < until:
            job = Job.objects.get(pk=jid)
            if not job.active and jid not in jobs.registry:
                if not done:
                    self.fail("Job ended before handoff: " + job.detail.get("message", ""))
                return job
            if not done and (
                job.detail.get("playStep") == step if step else job.detail["phase"] == "handoff"
            ):
                return job
            time.sleep(0.04)
        self.fail("Cloud job did not settle")

    def launch(self, tenant=None):
        tenant = tenant or self.t
        data = launch_data(tenant, "link", confirmed=True, createCloud=True)
        path = url(tenant, "launch")
        first = send(self.client, path, data)
        self.assertEqual(first.status_code, 200, first.content)
        again = send(self.client, path, data)
        self.assertEqual(again.json()["job"], first.json()["job"])
        return UUID(first.json()["job"])

    def test_profile_required_before_creating_a_phone(self):
        for state in ("missing", "locked", "unavailable"):
            with self.subTest(state=state), patch("portal.play_account.state", return_value=state):
                data = launch_data(self.t, "link", confirmed=True, createCloud=True)
                result = send(self.client, url(self.t, "launch"), data)
                self.assertEqual(result.status_code, 409)
                self.assertIn("Google Play", result.content.decode())
                self.assertFalse(Job.objects.exists())
                self.assertFalse(self.cloud.requests)

    async def managed_handoff(visit, phone, args, stop):
        visit.phone = phone
        visit.cancel = visit.guard = stop

        def pause(seconds):
            stop.wait(min(0.025, seconds))
            visit.check()

        visit.pause = pause
        await asyncio.to_thread(visit.wait_for_home)
        visit.identity = synthetic_identity()
        visit.at = stamp()
        return 1

    def managed_store(self, **options):
        from .test_play import SAMPLE, Store

        self.cloud.store = Store(**options)
        self.enterContext(patch.object(Visit, "__call__", new=type(self).managed_handoff))
        self.enterContext(patch.object(Visit, "read", return_value={"stp": 66}))
        self.enterContext(patch("portal.play_account.load", return_value=SAMPLE))
        return self.cloud.store

    def test_admin_resumes_setup_and_confirms_game_on_operator_job(self):
        from .test_play import SAMPLE

        store = self.managed_store(terms=True)
        jid = self.launch()
        pending = self.wait(jid, step="consent")
        self.t.refresh_from_db()
        self.assertEqual(self.t.cloud_setup, "assigned")
        self.assertEqual(pending.detail["phase"], "play")
        self.assertEqual(store.typed, [SAMPLE.email, SAMPLE.password])
        self.assertEqual(len(self.cloud.created), 1)
        self.assertFalse(self.cloud.stopped or self.t.signature)
        home = {"job": str(jid), "home": True}
        signal = {"job": str(jid)}
        resume = url(self.t, "resume-play")
        ready = url(self.t, "ready")
        self.assertEqual(send(self.client, resume, signal).status_code, 403)
        self.assertEqual(send(self.client, url(self.t, "open-store"), signal).status_code, 403)
        self.assertEqual(send(self.admin, resume, dict(signal, code="no")).status_code, 400)
        self.assertEqual(send(self.admin, ready, home).status_code, 409)
        self.assertEqual(send(self.admin, url(self.t, "open-store"), signal).status_code, 409)
        detail = self.client.get(url(self.t)).json()
        self.assertNotIn("setupLabel", detail)
        self.assertEqual(detail["active"]["playStep"], "consent")
        for actor in (self.client, self.admin):
            listed = actor.get("/api/games").json()["games"]
            task = next(g["work"] for g in listed if g["id"] == str(self.t.pk))
            self.assertEqual(task.get("playStep"), "consent" if actor == self.admin else None)
        for marker in (SAMPLE.email, SAMPLE.password, self.t.label, "new-id", "clousd.com"):
            self.assertNotIn(marker, str(detail))
        store.current = "listing"
        self.assertEqual(send(self.admin, resume, signal).status_code, 200)
        pending = self.wait(jid)
        self.assertEqual(pending.detail["playStep"], "opened")
        self.assertEqual(store.current, "game")
        self.assertEqual(send(self.admin, resume, signal).status_code, 409)
        self.assertEqual(send(self.client, ready, home).status_code, 403)
        self.assertEqual(send(self.admin, ready, home).status_code, 200)
        job = self.wait(jid, done=True)
        self.assertEqual(job.result, "success", job.detail)
        self.assertEqual(self.cloud.stopped, [("new-id", False)])
        self.t.refresh_from_db()
        self.assertTrue(self.t.signature)
        self.assertEqual(self.t.profile["stp"]["value"], 66)
        self.assertFalse(self.t.reserved or self.t.managed_play or self.t.handover)
        files = list((self.t.folder / "runs").glob("*.jsonl"))
        self.assertTrue(files)
        for text in [str(job.detail), str(self.t.profile), *(path.read_text() for path in files)]:
            for marker in (SAMPLE.email, SAMPLE.password, "MUST NOT BE DECODED", "example.invalid"):
                self.assertNotIn(marker, text)

    def test_operator_can_cancel_during_verification_without_further_input(self):
        store = self.managed_store(challenge=True)
        jid = self.launch()
        self.wait(jid, step="verify")
        actions = len(store.calls)
        response = send(self.client, url(self.t, "cancel"), {"job": str(jid), "action": "stop"})
        self.assertEqual(response.status_code, 200, response.content)
        job = self.wait(jid, done=True)
        self.assertEqual(job.result, "stopped", job.detail)
        self.assertFalse(any(path.endswith("/act") for _, path, _ in store.calls[actions:]))
        self.assertEqual(self.cloud.stopped, [("new-id", False)])
        self.t.refresh_from_db()
        self.assertFalse(self.t.signature)
        self.assertEqual(self.t.device, "new-id")
        self.assertTrue(self.t.managed_play)

    def test_prior_manual_reservation_never_gets_the_shared_login(self):
        self.t.handover.pop("managed_play")
        self.t.save(update_fields=["handover"])

        async def handoff(visit, phone, args, stop):
            visit.phone = phone
            visit.cancel = visit.guard = stop
            await asyncio.to_thread(visit.wait_for_home)
            visit.identity = synthetic_identity()
            visit.at = stamp()
            return 1

        with patch.object(Visit, "__call__", new=handoff), patch.object(
            Visit, "read", return_value={"stp": 66}
        ):
            jid = self.launch()
            pending = self.wait(jid)
            self.assertTrue(pending.detail["installNeeded"])
            self.t.refresh_from_db()
            self.assertEqual(self.t.cloud_setup, "assigned")
            self.assertEqual(self.t.device, "new-id")
            self.assertFalse(self.t.signature)
            self.assertEqual(len(self.cloud.created), 1)
            self.assertEqual([a["op"] for a in self.cloud.actions], ["installed", "intent"])
            self.assertFalse(self.cloud.stopped)
            store_path = url(self.t, "open-store")
            signal = {"job": str(jid)}
            self.assertEqual(send(self.client, store_path, signal).status_code, 403)
            self.assertEqual(send(self.admin, store_path, dict(signal, url="custom")).status_code, 400)
            self.assertEqual(send(self.admin, store_path, signal).status_code, 200)
            for _ in range(100):
                if len(self.cloud.actions) >= 3:
                    break
                time.sleep(0.04)
            self.assertEqual(len(self.cloud.actions), 3)
            self.assertEqual(self.cloud.actions[2], self.cloud.actions[1])
            self.assertFalse(self.cloud.stopped)
            self.assertEqual(
                send(
                    self.admin, url(self.t, "reserve"), dict(release=True, revision=self.t.revision)
                ).status_code,
                409,
            )
            home = dict(job=str(jid), home=True)
            self.assertEqual(send(self.admin, url(self.t, "ready"), home).status_code, 403)
            self.assertEqual(send(self.client, url(self.t, "ready"), home).status_code, 200)
            job = self.wait(jid, done=True)
            self.assertEqual(send(self.client, store_path, signal).status_code, 403)
        self.assertEqual(job.result, "success", job.detail)
        self.assertEqual(self.cloud.stopped, [("new-id", False)])
        self.t.refresh_from_db()
        self.assertTrue(self.t.signature)
        self.assertEqual(self.t.device, "new-id")
        self.assertFalse(self.t.cloud_setup or self.t.handover or self.t.enrollee)
        self.assertEqual(self.t.profile["stp"]["value"], 66)
        self.assertEqual(self.t.phone_state["state"], "stopped")
        self.assertNotIn("new-id", self.client.get(url(self.t)).content.decode())
        self.assertEqual(len(self.cloud.created), 1)

    def test_no_balance_on_worker_leaves_reservation_cancellable(self):
        self.cloud.bal = 0
        job = self.wait(self.launch(), done=True)
        self.assertEqual(job.result, "incomplete")
        self.assertIn("共用餘額不足", job.detail["message"])
        self.t.refresh_from_db()
        self.assertTrue(self.t.can_release)
        self.assertEqual(self.cloud.created, [])
        self.assertEqual(self.cloud.stopped, [])

    def test_four_first_boots_share_one_account_and_keep_separate_phones(self):
        tenants = [self.t]
        for n in range(2, 6):
            t = Tenant.objects.create(name=f"Tenant {n}", character=f"Test{n}")
            result = send(
                self.admin,
                url(t, "reserve"),
                dict(
                    device="new",
                    provider="clousd",
                    owner=self.u.pk,
                    revision=t.revision,
                    grantOperator=True,
                ),
            )
            self.assertEqual(result.status_code, 200)
            t.refresh_from_db()
            tenants.append(t)

        def accept(payload):
            return self.cloud.accept(payload, name="new-" + payload["label"].split()[-1])

        self.cloud.after_create = accept
        release = Event()

        async def hold(visit, phone, args, stop):
            visit.update("pending", phase="handoff")
            await asyncio.to_thread(release.wait, 15)
            return 0

        with patch.object(Visit, "__call__", new=hold):
            try:
                ids = [self.launch(t) for t in tenants[:4]]
                for jid in ids:
                    self.wait(jid)
                fifth = tenants[-1]
                result = send(
                    self.client,
                    url(fifth, "launch"),
                    launch_data(fifth, "link", confirmed=True, createCloud=True),
                )
                self.assertEqual(result.status_code, 409)
                self.assertEqual(len(self.cloud.created), 4)
                self.assertEqual(len({p["idempotency_key"] for p in self.cloud.created}), 4)
                self.assertEqual(
                    {p["label"] for p in self.cloud.created}, {t.label for t in tenants[:4]}
                )
                self.assertFalse(self.cloud.stopped)
            finally:
                release.set()
            for jid in ids:
                self.assertEqual(self.wait(jid, done=True).result, "stopped")
        self.assertEqual(len(set(self.cloud.stopped)), 4)
        for t in tenants[:4]:
            t.refresh_from_db()
            self.assertEqual(t.device, "new-" + t.label.split()[-1])
            self.assertEqual(t.cloud_setup, "assigned")
            self.assertEqual(t.phone_state["state"], "stopped")
        fifth.refresh_from_db()
        self.assertEqual(fifth.cloud_setup, "new")
