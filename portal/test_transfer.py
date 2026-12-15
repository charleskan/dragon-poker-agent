"""Offline tests for Google Play setup and one-shot game credential delivery."""

from base64 import b64decode, b64encode
from contextlib import contextmanager, nullcontext
import json
from threading import Event, Thread
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import cv2 as cv
import numpy as np

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from django.db import transaction
from django.conf import settings
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings

from drapo.device import PACKAGE
from drapo.registration import Unrecognized
from . import dispatch, play_account, transfer, transfer_screen
from .game_transfer import Transfer
from .models import Audit, Job
from .test_cloud import HOME_ROWS
from .tests import fixtures, launch_data, send, synthetic_identity, url

PLAY = "/api/admin/google-play"
PROFILE = dict(
    email="mock@example.invalid", password="test-only !#95", standardTerms=False, dedicated=True
)
GAME = ["MockPasskey44", "DemoOnly21"]


@override_settings(CLOUD=True, COMPONENT="web", LOCAL=False)
class PlayCloud(TestCase):
    def setUp(self):
        fixtures(self)
        self.headers = self.enterContext(patch("portal.play_account._headers", return_value={}))
        self.save = self.enterContext(patch("requests.post"))
        self.load = self.enterContext(patch("requests.get"))
        self.save.return_value = Mock(status_code=200)
        self.save.return_value.json.return_value = {"state": "ENABLED"}

    def test_write_only_admin_and_worker_only_read(self):
        self.assertEqual(self.admin.get(PLAY, secure=True).json()["status"], "unknown")
        self.assertEqual(send(self.admin, PLAY + "/save", PROFILE, secure=True).json(), {"saved": True})
        req = self.save.call_args
        self.assertEqual(req.args, (play_account.SECRET_URL + ":addVersion",))
        self.assertFalse(req.kwargs["allow_redirects"])
        encoded = req.kwargs["json"]["payload"]
        self.assertEqual(
            json.loads(b64decode(encoded["data"])),
            {k: v for k, v in PROFILE.items() if k != "dedicated"},
        )
        info = self.admin.get(PLAY, secure=True).json()
        self.assertEqual(info["status"], "saved")
        self.assertTrue(info["savedAt"])
        for value in [PROFILE["email"], PROFILE["password"]]:
            self.assertNotIn(
                value, str(info) + str(list(Audit.objects.values())) + str(self.headers.call_args_list)
            )
        with self.assertRaises(play_account.ProfileUnavailable):
            play_account.load()
        self.load.assert_not_called()
        self.load.return_value = Mock(status_code=200)
        self.load.return_value.json.return_value = {"payload": encoded}
        with override_settings(COMPONENT="worker"):
            login = play_account.load()
            self.assertEqual(login.email, PROFILE["email"])
            self.assertEqual(login.password, PROFILE["password"])
            self.assertFalse(login.standard_terms)
            self.assertEqual(send(self.admin, PLAY + "/save", PROFILE, secure=True).status_code, 403)
        self.save.assert_called_once()
        self.assertEqual(
            self.load.call_args.args, (play_account.SECRET_URL + "/versions/latest:access",)
        )
        self.assertFalse(self.load.call_args.kwargs["allow_redirects"])

    def test_access_validation_and_csrf(self):
        self.assertEqual(self.client.get(PLAY, secure=True).status_code, 403)
        self.assertEqual(send(self.client, PLAY + "/save", PROFILE, secure=True).status_code, 403)
        self.assertEqual(send(self.admin, PLAY + "/save", PROFILE).status_code, 403)
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        self.assertEqual(send(browser, PLAY + "/save", PROFILE, secure=True).status_code, 403)
        for changed in [
            dict(email="bad"),
            dict(password=""),
            dict(password="oops\n"),
            dict(dedicated=1),
            dict(standardTerms=0),
            dict(transfer="never"),
        ]:
            reply = send(self.admin, PLAY + "/save", dict(PROFILE, **changed), secure=True)
            self.assertEqual(reply.status_code, 400)
        with override_settings(CLOUD=False):
            self.assertEqual(send(self.admin, PLAY + "/save", PROFILE, secure=True).status_code, 403)
        self.save.assert_not_called()

    def test_unknown_writes_are_not_retried_or_echoed(self):
        self.save.side_effect = TimeoutError(PROFILE["password"])
        response = send(self.admin, PLAY + "/save", PROFILE, secure=True)
        self.assertEqual(response.status_code, 502)
        self.assertNotIn(PROFILE["password"], str(response.json()))
        self.save.assert_called_once()
        self.assertFalse(Audit.objects.filter(event=play_account.SAVED).exists())
        self.save.side_effect = None
        self.save.return_value.status_code = 403
        self.assertEqual(send(self.admin, PLAY + "/save", PROFILE, secure=True).status_code, 503)

    def test_new_phone_reservation_and_preflight_before_billing(self):
        self.assertEqual(
            send(
                self.admin,
                url(self.t, "reserve"),
                dict(provider="clousd", owner=self.u.pk, device="new", revision=1),
            ).status_code,
            200,
        )
        self.t.refresh_from_db()
        self.assertTrue(self.t.managed_play)
        with patch("portal.dispatch.invoke"), patch("portal.play_account.state") as state:
            result = send(
                self.client,
                url(self.t, "launch"),
                launch_data(self.t, "link", confirmed=True, createCloud=True),
            )
            self.assertEqual(result.status_code, 200)
            state.assert_not_called()
        with transaction.atomic():
            (job,) = dispatch._claim("execution", 1)
        self.load.return_value.status_code = 404
        with override_settings(COMPONENT="worker"), patch("portal.jobs.Runner") as runner:
            self.assertIsNone(dispatch._launch(job))
            runner.assert_not_called()
        job.refresh_from_db()
        self.assertFalse(job.active)
        self.assertIn("沒有建立手機", job.detail["message"])
        self.assertFalse(self.t.handover.get("submitted"))

    def test_old_reservation_requires_explicit_owner_upgrade_without_new_device(self):
        t = self.t
        t.label, t.device, t.enrollee = "Drapo JP " + "a" * 16, "original-phone", self.u
        t.handover = dict(cloud_key="1" * 32, managed_play=False, started=True, submitted=True)
        t.save()
        data = dict(dedicated=True, revision=t.revision)
        self.assertTrue(self.admin.get(url(t)).json()["canEnablePlay"])
        self.assertNotIn("canEnablePlay", self.client.get(url(t)).json())
        self.assertEqual(send(self.client, url(t, "enable-play"), data).status_code, 403)
        self.assertEqual(
            send(self.client, url(t, "launch"), launch_data(t, "link", confirmed=True)).status_code, 409
        )
        self.assertEqual(send(self.admin, url(t, "enable-play"), data).status_code, 200)
        t.refresh_from_db()
        self.assertTrue(t.managed_play)
        self.assertEqual(t.device, "original-phone")
        self.assertFalse(t.can_enable_play)
        self.assertFalse(Job.objects.exists())
        for changed in [
            {"managed_play": None},
            {"submitted": False},
            {"cloud_key": "wrong"},
            {"previous": {"device": "original"}},
        ]:
            t.handover = (
                dict(cloud_key="1" * 32, managed_play=False, started=True, submitted=True) | changed
            )
            self.assertFalse(t.can_enable_play)


def encrypt(offer, values=GAME, *, other=False):
    key = serialization.load_der_public_key(b64decode(offer["publicKey"]))
    label = f"drapo-transfer-v1/{offer['job']}/{offer['token']}".encode()
    cipher = key.encrypt(
        json.dumps(values).encode(),
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=b"other-job" if other else label,
        ),
    )
    return dict(
        job=offer["job"], token=offer["token"], cipher=b64encode(cipher).decode(), confirmed=True
    )


def node(text, x, y, *, edit=False, **kwargs):
    return dict(
        {
            "text": text,
            "pkg": PACKAGE,
            "b": [2 * x - 52, 2 * y - 24, 2 * x + 52, 2 * y + 24],
            "class": "android.widget.EditText" if edit else "android.widget.Button",
            "click": True,
        },
        **kwargs,
    )


def scene(*nodes, seq=1):
    return dict(package=PACKAGE, seq=seq, screen={"w": 1080, "h": 2400}, ui=list(nodes))


def input_scene(values=(), focus=None):
    return scene(
        node("ユーザー認証", 270, 300),
        node("以前の端末で発行した", 270, 358),
        node("PassKey:", 136, 450),
        node(values[0] if values else "", 270, 490, edit=True, id="passkey", focused=focus == 0),
        node("パスワード", 138, 532),
        node(
            "••••" if len(values) > 1 else "",
            270,
            570,
            edit=True,
            id="password",
            password=True,
            focused=focus == 1,
        ),
        node("キャンセル", 170, 715),
        node("OK", 352, 715),
    )


class Handset:
    """Only the expected gesture advances to a new synthetic Android screen."""

    name = "cloud-unit"
    path = "/devices/cloud-unit"

    def __init__(self):
        self.page = "title"
        self.seq = 0
        self.values = []
        self.focus = None
        self.events = []
        self.stale = False
        self.fail_input = False

    def observe(self):
        if self.page == "title":
            return scene(node("機種変更はこちらから", 410, 1032))
        if self.page == "input":
            return input_scene(self.values, self.focus)
        if self.page == "confirm":
            return scene(
                node("最終確認", 262, 340),
                node("本当に機種変更を行ってよろしいですか？", 274, 458),
                node("OK", 343, 714),
            )
        if self.page == "complete":
            return scene(node("ユーザー情報の変更が完了しました。", 270, 372), node("OK", 272, 590))
        image = np.zeros((1200, 540, 3), np.uint8)
        return dict(scene(), image=dict(data=b64encode(cv.imencode(".jpg", image)[1]).decode()))

    def call(self, method, path, payload=None):
        if method == "GET":
            assert path == self.path + "/observe?w=720&ui=1"
            self.seq += 2 if self.stale else 1
            return dict(self.observe(), seq=self.seq)
        assert path == self.path + "/act" and payload["seq"] == self.seq and payload["settle"] is True
        self.seq += 1
        if payload["op"] == "text":
            assert self.focus == len(self.values)
            self.events.append("text")
            self.values.append(payload["text"])
            if self.fail_input:
                raise TimeoutError(payload["text"])
        else:
            assert payload["op"] == "tap"
            point = (payload["x"] // 2, payload["y"] // 2)
            self.events.append(point)
            if point == (410, 1032):
                self.page = "input"
            elif point in ((270, 490), (270, 570)):
                self.focus = 0 if point[1] == 490 else 1
            elif point == (352, 715):
                self.page = "confirm"
            elif point == (343, 714):
                self.page = "complete"
            elif point == (272, 590):
                self.page = "home"
            else:
                raise AssertionError("unexpected tap")
        return {"ok": True, "seq": self.seq}


@override_settings(CLOUD=True, COMPONENT="worker", LOCAL=False)
class TransferTests(TestCase):
    def setUp(self):
        fixtures(self)
        t = self.t
        t.enrollee, t.device, t.label = self.u, Handset.name, "Drapo JP " + "f" * 16
        t.handover = dict(cloud_key="1" * 32, managed_play=True, submitted=True, started=True)
        t.save()
        self.job = Job.objects.create(
            tenant=t,
            action="link",
            actor=self.u,
            result="running",
            execution="test-execution",
            options={"revision": t.revision},
            detail={"phase": "transfer", "transferStep": "input"},
        )
        self.delivery = transfer.Delivery(t, self.job.pk, self.job.execution)
        self.offer = url(t, "transfer")
        self.submit = self.offer + "/submit"
        self.until = time.monotonic() + 240
        self.phone = Handset()
        self.reported = []
        self.visit = SimpleNamespace(
            phone=self.phone,
            delivery=self.delivery,
            check=Mock(),
            pause=Mock(),
            transfer_step=self.report,
            router=SimpleNamespace(agent=None),
        )

    def report(self, stage, message):
        self.reported.append((stage, message))
        self.job.detail.update(phase="transfer", transferStep=stage, message=message)
        self.job.save(update_fields=["detail"])
        if stage == "input":
            self.assertEqual(self.phone.events, [(410, 1032)])
            challenge = self.client.get(self.offer).json()
            self.assertEqual(send(self.client, self.submit, encrypt(challenge)).status_code, 200)

    def test_real_key_to_recognized_title_form_confirmation_and_home(self):
        with patch("portal.transfer_screen.recognize", return_value=HOME_ROWS):
            Transfer(self.visit, self.until).run()
        self.assertEqual(self.phone.values, GAME)
        self.assertEqual(
            self.phone.events,
            [(410, 1032), (270, 490), "text", (270, 570), "text", (352, 715), (343, 714), (272, 590)],
        )
        self.assertEqual(
            [s for s, _ in self.reported], ["title", "form", "input", "sending", "checking"]
        )
        self.job.refresh_from_db()
        self.assertEqual(self.job.options, {"revision": 1})
        for value in GAME:
            self.assertNotIn(
                value, str(self.reported) + str(list(Audit.objects.values())) + str(self.job.detail)
            )

    def test_lost_ack_and_stale_screen_never_retry(self):
        self.phone.fail_input = True
        with self.assertRaises(Unrecognized) as exc:
            Transfer(self.visit, self.until).run()
        self.assertNotIn(GAME[0], str(exc.exception))
        self.assertEqual(self.phone.values, GAME[:1])
        self.assertEqual(self.phone.events.count("text"), 1)
        self.phone.stale = True
        with self.assertRaises(Unrecognized):
            Transfer(self.visit, self.until).run()
        self.assertEqual(self.phone.events.count("text"), 1)

    def test_only_designated_owner_no_plaintext_and_one_consumption(self):
        def ready():
            self.assertEqual(self.admin.get(self.offer).status_code, 403)
            self.assertEqual(Client().get(self.offer).status_code, 401)
            self.assertEqual(self.client.get(url(self.other, "transfer")).status_code, 404)
            offer = self.client.get(self.offer).json()
            response = encrypt(offer)
            self.assertEqual(send(self.admin, self.submit, response).status_code, 403)
            for changed in [
                dict(confirmed=False),
                dict(job=str(uuid4())),
                dict(token="invalid"),
                dict(password="raw"),
                dict(cipher="wrong"),
                dict(cipher="*" * 512),
            ]:
                self.assertEqual(send(self.client, self.submit, response | changed).status_code, 400)
            self.assertEqual(send(self.client, self.submit, response).status_code, 200)
            self.assertEqual(send(self.client, self.submit, response).status_code, 409)
            self.assertEqual(self.client.get(self.offer).status_code, 409)
            job = Job.objects.get(pk=self.job.pk)
            public = str(self.client.get(url(self.t)).json()) + str(
                self.admin.get(url(self.t, "progress")).json()
            )
            for value in [response["cipher"], offer["token"], offer["publicKey"], self.t.device, *GAME]:
                self.assertNotIn(value, public)
            for value in [*GAME, "PRIVATE KEY"]:
                self.assertNotIn(value, str(job.options))

        self.assertEqual(self.delivery.receive(self.until, lambda _: None, ready), GAME)
        self.assertNotIn("transfer", Job.objects.get(pk=self.job.pk).options)

    def test_invalid_proofs_and_unexpected_values_are_consumed(self):
        for data, wrong in [(GAME, True), (["ok", "bad\n"], False), (["a"], False), (["", "b"], False)]:

            def ready():
                offer = self.client.get(self.offer).json()
                self.assertEqual(
                    send(self.client, self.submit, encrypt(offer, data, other=wrong)).status_code, 200
                )

            with self.assertRaises(Unrecognized):
                self.delivery.receive(self.until, lambda _: None, ready)
            self.assertNotIn("transfer", Job.objects.get(pk=self.job.pk).options)

    def test_stop_expiry_revocation_changed_device_and_interruption(self):
        def ready():
            offer = self.client.get(self.offer).json()
            self.assertEqual(send(self.client, self.submit, encrypt(offer)).status_code, 200)
            self.assertTrue(dispatch.stop(self.job.pk, "stop"))
            self.assertNotIn("transfer", Job.objects.get(pk=self.job.pk).options)

        with self.assertRaises(Unrecognized):
            self.delivery.receive(self.until, lambda _: None, ready)
        self.job.stop = ""
        self.job.save(update_fields=["stop"])

        def expire():
            with patch("portal.transfer.time.time", return_value=time.time() + 700):
                self.assertEqual(self.client.get(self.offer).status_code, 409)
            self.grant.operate = False
            self.grant.save()
            self.assertEqual(self.client.get(self.offer).status_code, 403)
            self.grant.operate = True
            self.grant.save()
            self.t.__class__.objects.filter(pk=self.t.pk).update(device="other-phone")
            self.assertEqual(self.client.get(self.offer).status_code, 409)
            with self.assertRaises(Unrecognized):
                self.delivery.check()
            with transaction.atomic():
                dispatch._interrupted(dispatch.lock())
            self.assertNotIn("transfer", Job.objects.get(pk=self.job.pk).options)

        with self.assertRaises(Unrecognized):
            self.delivery.receive(self.until, lambda _: None, expire)

    def test_power_or_google_commands_cannot_confirm_transfer(self):
        job = str(self.job.pk)
        self.assertEqual(
            send(self.admin, url(self.t, "ready"), dict(job=job, home=True)).status_code, 409
        )
        self.assertEqual(send(self.admin, url(self.t, "resume-play"), dict(job=job)).status_code, 409)
        self.job.detail = {"phase": "play", "playStep": "verify"}
        self.job.save(update_fields=["detail"])
        self.assertEqual(send(self.client, url(self.t, "resume-play"), dict(job=job)).status_code, 403)
        self.assertEqual(send(self.admin, url(self.t, "resume-play"), dict(job=job)).status_code, 200)
        self.assertEqual(send(self.admin, url(self.t, "resume-play"), dict(job=job)).status_code, 409)
        self.job.refresh_from_db()
        self.assertEqual(self.job.command, "resume")


@override_settings(CLOUD=True, COMPONENT="worker", LOCAL=False)
class WorkerLink(TransactionTestCase):
    """Drive a full reservation through the web queue and real worker threads."""

    def test_first_boot_store_and_console_submission(self):
        from .cloud_visit import CloudVisit
        from .game import stamp
        from .test_play import SAMPLE, Store
        from .test_provision import Cloud, reserve

        fixtures(self)
        cloud = Cloud()
        cloud.install(self)
        game, store = Handset(), Store()
        game.path, game.name = store.path, store.name

        def call(method, path, payload):
            if store.current == "game" and "/action" not in path:
                return game.call(method, path, payload)
            return store.call(method, path, payload)

        cloud.store = SimpleNamespace(call=call)

        def play(visit):
            def pause(_):
                visit.cancel.wait(0.012)
                visit.check()

            visit.pause = pause
            visit.wait_for_home()
            # Existing tests cover home identity and the inventory scan separately.
            visit.identity = synthetic_identity()
            visit.at = stamp()
            return 1

        for client in (self.admin, self.client):
            client.defaults["HTTP_HOST"] = settings.ORIGIN_HOST
        for ctx in (
            patch("portal.dispatch.invoke"),
            patch("portal.jobs.keep_awake", new=nullcontext),
            patch("portal.jobs.reader_available", return_value=True),
            patch("portal.cloud_vision.prepare"),
            patch.object(CloudVisit, "session", new=play),
            patch.object(CloudVisit, "read", return_value={"stp": 33}),
            patch(
                "portal.play_account._worker_record",
                return_value={
                    "email": SAMPLE.email,
                    "password": SAMPLE.password,
                    "standardTerms": False,
                },
            ),
            patch("portal.transfer_screen.recognize", return_value=HOME_ROWS),
            override_settings(TESTING=False),
        ):
            self.enterContext(ctx)
        reserve(self)
        result = send(
            self.client,
            url(self.t, "launch"),
            launch_data(self.t, "link", confirmed=True, createCloud=True),
        )
        self.assertEqual(result.status_code, 200)
        shutdown = Event()
        thread = Thread(target=dispatch.serve, args=("first-link", shutdown), kwargs={"pause": 0.03})
        thread.start()
        try:
            end = time.monotonic() + 10
            while time.monotonic() < end:
                job = Job.objects.get()
                if not job.active or job.detail.get("transferStep") == "input":
                    break
                time.sleep(0.04)
            self.assertEqual(job.detail.get("transferStep"), "input", job.detail.get("message"))
            self.assertEqual(store.typed, [SAMPLE.email, SAMPLE.password])
            self.assertEqual(game.events, [(410, 1032)])
            self.assertEqual(self.admin.get(url(self.t, "transfer")).status_code, 403)
            challenge = self.client.get(url(self.t, "transfer")).json()
            self.assertEqual(
                send(self.client, url(self.t, "transfer/submit"), encrypt(challenge)).status_code, 200
            )
            thread.join(8)
        finally:
            shutdown.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        job.refresh_from_db()
        self.assertEqual(job.result, "success", job.detail.get("message"))
        self.assertEqual(game.values, GAME)
        self.assertEqual(len(cloud.created), 1)
        self.assertEqual(cloud.stopped, [(game.name, False)])
        self.t.refresh_from_db()
        self.assertTrue(self.t.signature)
        self.assertFalse(self.t.reserved or job.options)
        logs = str(job.detail) + str(self.t.profile) + str(list(Audit.objects.values()))
        for secret in [SAMPLE.email, SAMPLE.password, *GAME]:
            self.assertNotIn(secret, logs)


class LocalVerification(SimpleTestCase):
    def test_probe_stops_at_empty_form_and_reports_when_login_was_skipped(self):
        from scripts.verify_play import Probe
        from .test_play import Store, SAMPLE

        for installed in (True, False):
            game = Handset()
            store = Store(installed=installed)
            game.name, game.path = store.name, store.path
            calls = store.call

            def request(method, path, payload=None):
                if store.current == "game" and "/action" not in path:
                    return game.call(method, path, payload)
                return calls(method, path, payload)

            store.call = request
            codes = []
            probe = Probe(store, Event(), time.monotonic() + 10, codes.append)
            probe.pause = lambda _: None
            with patch("builtins.print"), patch("portal.game_transfer.Transfer.fill") as fill:
                probe.run(SAMPLE)
                fill.assert_not_called()
            self.assertEqual(game.events, [(410, 1032)])
            self.assertEqual(game.values, [])
            self.assertIn("blank_form", codes)
            self.assertIn("login_not_tested" if installed else "login_submitted", codes)
            self.assertIn("installation_not_tested" if installed else "installation_tapped", codes)
            self.assertNotIn(SAMPLE.password, str(codes))
            self.assertNotIn(SAMPLE.email, str(codes))
            for code in codes:
                self.assertRegex(code, r"^[a-z_]{1,32}$")
            acknowledgements = [s for s in codes if s.startswith("ack_")]
            self.assertEqual(
                acknowledgements,
                []
                if installed
                else [
                    "ack_sign_in",
                    "ack_focus_email",
                    "ack_email",
                    "ack_submit_email",
                    "ack_password",
                    "ack_submit_password",
                    "ack_install",
                ],
            )
            self.assertEqual(store.typed, [] if installed else [SAMPLE.email, SAMPLE.password])

    def test_local_terminal_checks_consent_ownership_and_shutdown(self):
        import os
        import warnings
        from scripts import verify_play
        from .test_play import SAMPLE

        label = "Drapo JP " + "8" * 16
        device = dict(name="dedicated", label=label, state="stopped")
        for case in ("cancel", "taken", "interrupted", "unconfirmed"):
            events = []
            phone = Mock()
            phone.name = device["name"]
            phone.devices.side_effect = [
                [dict(device, state="running") if case == "taken" else device],
                [dict(device, state="running")],
            ]
            phone.state.return_value = "running" if case == "unconfirmed" else "stopped"

            @contextmanager
            def lease(manage):
                self.assertIs(manage, True)
                events.append("acquired")
                try:
                    yield phone
                finally:
                    events.append("released")

            phone.lease = lease
            with (
                self.subTest(case=case),
                warnings.catch_warnings(),
                patch.dict(os.environ, {}, clear=True),
                patch("os.umask"),
                patch("django.setup"),
                patch("signal.signal"),
                patch("sys.stdin.isatty", return_value=True),
                patch("sys.stdout.isatty", return_value=True),
                patch("sys.argv", ["verify-play", label]),
                patch(
                    "getpass.getpass",
                    side_effect=["test-key", SAMPLE.email, SAMPLE.password, SAMPLE.password],
                ),
                patch("builtins.input", return_value="START" if case != "cancel" else "NO"),
                patch("builtins.print") as printed,
                patch.object(verify_play, "notice", side_effect=events.append),
                patch.object(verify_play, "connect", return_value=phone),
                patch("scripts.play_session.verify_phone", side_effect=[False, True]),
                patch.object(verify_play.Probe, "pause"),
                patch.object(verify_play.Probe, "run") as run,
            ):
                if case == "interrupted":
                    run.side_effect = InterruptedError
                    with self.assertRaises(InterruptedError):
                        verify_play.run()
                elif case == "taken":
                    with self.assertRaises(ValueError):
                        verify_play.run()
                else:
                    verify_play.run()
                if case in ("cancel", "taken"):
                    self.assertNotIn("acquired", events)
                    run.assert_not_called()
                else:
                    run.assert_called_once()
                    last = "check_power" if case == "unconfirmed" else "stopped"
                    expected = ["acquired"]
                    if case == "interrupted":
                        expected.append("stopped_by_interrupted")
                    expected.extend(["closing", "released", last])
                    self.assertEqual(events[-len(expected) :], expected)
                for value in ["test-key", SAMPLE.email, SAMPLE.password]:
                    self.assertNotIn(value, str(events) + str(printed.call_args_list))

    def test_read_only_local_env_no_login_or_power(self):
        import os
        import warnings
        from scripts import verify_play
        from .test_play import SAMPLE

        label = "Drapo JP " + "0" * 16
        saved = dict(
            CLOUSD_API_KEY="test-key",
            GOOGLE_PLAY_EMAIL=SAMPLE.email,
            GOOGLE_PLAY_PASSWORD=SAMPLE.password,
        )
        with (
            warnings.catch_warnings(),
            patch.dict(os.environ, {}, clear=True),
            patch("os.umask"),
            patch("django.setup"),
            patch("sys.argv", ["verify_play", label, "--check-only"]),
            patch("scripts.play_env.load", return_value=saved.copy()),
            patch("getpass.getpass", side_effect=AssertionError),
            patch("builtins.input", side_effect=AssertionError),
            patch("builtins.print") as output,
            patch.object(verify_play, "notice") as codes,
            patch.object(verify_play, "connect") as client,
            patch.object(verify_play.Probe, "run") as run,
        ):
            verify_play.run()
        client.assert_called_once_with(label, "test-key")
        client.return_value.lease.assert_not_called()
        run.assert_not_called()
        for value in saved.values():
            self.assertNotIn(value, str(output.call_args_list) + str(codes.call_args_list))

    def test_local_diagnostics_never_report_provider_content(self):
        from scripts.verify_play import failure_code
        from .test_play import SAMPLE

        for exc, expected in (
            (RuntimeError("Clousd HTTP 403 on " + SAMPLE.email), "denied"),
            (RuntimeError(SAMPLE.password), "provider"),
            (ValueError(SAMPLE.password), "invalid_response"),
            (InterruptedError(), "interrupted"),
        ):
            self.assertEqual(failure_code(exc), expected)

    def test_probe_cannot_attach_or_pick_another_phone(self):
        from scripts.verify_play import connect

        label = "Drapo JP " + "7" * 16
        phone = dict(name="dedicated", label=label, state="stopped")
        with patch("drapo.device.Clousd") as client:
            for items in [
                [],
                [phone, phone],
                [dict(phone, label="Other")],
                [dict(phone, state="running")],
                [dict(phone, kind="local")],
                [dict(phone, burner=True)],
            ]:
                client.return_value.devices.return_value = items
                with self.assertRaises(ValueError):
                    connect(label, "test-only")
            client.return_value.lease.assert_not_called()
            client.return_value.power.assert_not_called()


class ScreenTests(SimpleTestCase):
    def test_reject_sensitive_foreign_ambiguous_or_misordered_forms(self):
        read = transfer_screen.read
        self.assertEqual(read(input_scene()).kind, "form")
        single = input_scene()
        del single["ui"][4:6]
        self.assertEqual(read(single).kind, "blocked")
        for text in ("アカウントリセット", "ユーザーID", "アカウント削除", "パスキー発行", "購入"):
            data = input_scene()
            data["ui"].append(node(text, 130, 248))
            self.assertEqual(read(data).kind, "blocked")
        for changes in [dict(package="other"), dict(ui_error=True), dict(seq=-1)]:
            with self.assertRaises(Unrecognized):
                read(input_scene() | changes)
        data = input_scene()
        data["ui"].append(node("", 220, 410, pkg="other", edit=True, focused=True))
        with self.assertRaises(Unrecognized):
            read(data)
        data = input_scene()
        data["ui"][3]["id"] = "password"
        self.assertEqual(read(data).kind, "blocked")
        data = input_scene()
        data["ui"].append(node("OK", 172, 724))
        self.assertIsNone(read(data).target)
        data = input_scene()
        data["ui"].append(node("機種変更はこちらから", 410, 1032))
        self.assertEqual(read(data).kind, "form")

    def test_canvas_needs_labels_context_geometry_and_focus(self):
        labels = [("以前の端末で発行した", 266, 345), ("PassKey:", 135, 460), ("Password:", 140, 550)]
        bars = [(87, 470, 350, 32, False, True), (87, 560, 350, 32, False, False)]
        page = transfer_screen.classify(labels, [], [("OK", 342, 680)], True, bars=bars)
        self.assertEqual(page.kind, "form")
        self.assertTrue(page.fields[0].focused)
        self.assertFalse(page.fields[1].focused)
        self.assertFalse(
            transfer_screen.classify(labels, [], [("OK", 342, 680)], False, bars=bars).fields[0].focused
        )
        self.assertEqual(
            transfer_screen.classify(labels[1:], [], [("OK", 342, 680)], True, bars=bars).kind, "blocked"
        )
        self.assertEqual(transfer_screen.classify(labels, [], [], True, bars=bars * 2).kind, "blocked")
