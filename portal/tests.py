"""Access, isolation, real menu replay and job concurrency. No cloud traffic."""

from datetime import timedelta
from datetime import datetime, timezone as utc_clock
from pathlib import Path
from types import SimpleNamespace
import asyncio
from threading import Event, Thread
import os
import time
from unittest.mock import patch
from uuid import uuid4
from unittest import skipUnless

import cv2 as cv
import numpy as np

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from drapo.device import Frame, PACKAGE
from drapo.registration import Unrecognized
from . import jobs
from .accounts import issue
from .game import modes, record, sample, value
from .identity import Identity
from .http import Problem
from .imports import dimensions
from .models import Job, Membership, Tenant, Ticket
from .sync import Visit

STRONG = "Crystal-fjord_721!nectar"
FAST = ["django.contrib.auth.hashers.MD5PasswordHasher"]
ORIGINAL = Path("private/web-capture/setupA/home.png").exists()


def send(client, url, data, **kw):
    return client.post(url, data=data, content_type="application/json", **kw)


def url(t, op=""):
    return "/api/games/" + str(t.pk) + ("/" + op if op else "")


def launch_data(t, action="preview", **kwargs):
    return {
        "nonce": str(uuid4()),
        "id": "grass",
        "action": action,
        "revision": t.revision,
        "count": 1,
        "sp": "off",
        **kwargs,
    }


def synthetic_identity():
    """A stable, non-uniform character tag for binding and duplicate checks."""
    label = np.zeros((20, 108), dtype=np.uint8)
    cv.putText(label, "Test hero", (2, 16), cv.FONT_HERSHEY_SIMPLEX, 0.58, 255, 2)
    return Identity(cv.imencode(".png", label)[1].tobytes())


def fixtures(test):
    test.owner = User.objects.create_superuser("owner", password=None)
    test.u = User.objects.create_user("helper")
    test.t = Tenant.objects.create(
        name="First",
        character="Rowan",
        limit=3,
        profile=record({}, dict(stp=20, capacity=14, stones=0), "manual"),
        phone_state={"state": "stopped", "time": "2026-01-01T01:01:01+00:00", "balance": "$12.34"},
    )
    test.other = Tenant.objects.create(
        name="Other",
        character="Reed",
        profile=record({}, dict(stp=90, capacity=75, stones=99), "manual"),
    )
    test.grant = Membership.objects.create(tenant=test.t, user=test.u, operate=True)
    test.admin = Client()
    test.admin.force_login(test.owner)
    test.client.force_login(test.u)


class Authentication(TestCase):
    def setUp(self):
        self.u = User.objects.create_user("mochi", password=None)
        self.client = Client(enforce_csrf_checks=True)

    def token(self):
        return {"HTTP_X_CSRFTOKEN": self.client.get("/api/session").json()["csrf"]}

    def test_csrf_origin_assets_and_cookies(self):
        self.assertEqual(self.client.get("/api/games").status_code, 401)
        self.assertEqual(send(self.client, "/api/login", {}).status_code, 403)
        token = self.token()
        self.assertEqual(
            send(
                self.client, "/api/login", {}, HTTP_ORIGIN="https://elsewhere.invalid", **token
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/api/session", HTTP_SEC_FETCH_SITE="cross-site").status_code, 403
        )
        for wrong in ("testserver:8999", "wrong.local"):
            self.assertEqual(self.client.get("/", HTTP_HOST=wrong).status_code, 400)
        self.assertEqual(self.client.get("/assets/app.js").status_code, 200)
        for secret in (
            "/assets/django.secret",
            "/private/probe.json",
            "/private/web/drapo.sqlite3",
            "/assets/%2e%2e%2fsettings.py",
            "/assets/models.py",
            "/admin/",
        ):
            self.assertEqual(self.client.get(secret).status_code, 404)
        page = self.client.get("/")
        self.assertIn("frame-ancestors 'none'", page["Content-Security-Policy"])
        self.assertIn("no-store", page["Cache-Control"])
        self.assertNotIn(b"Sora", page.content)
        self.assertTrue(self.client.cookies[settings.SESSION_COOKIE_NAME]["httponly"])

    def test_invite_login_change_and_logout(self):
        code = issue(self.u)
        self.assertNotEqual(Ticket.objects.get().digest, code)
        bad = send(self.client, "/api/activate", dict(token=code, password="short"), **self.token())
        self.assertEqual(bad.status_code, 400)
        self.assertTrue(Ticket.objects.exists())
        data = dict(token=code, password=STRONG)
        activated = send(self.client, "/api/activate", data, **self.token())
        self.assertEqual(activated.status_code, 200)
        self.assertEqual(activated.json()["user"]["role"], "user")
        self.assertEqual(send(self.client, "/api/activate", data, **self.token()).status_code, 410)
        self.assertFalse(Ticket.objects.exists())
        self.assertEqual(
            send(self.client, "/api/password", {"password": STRONG + "2"}, **self.token()).status_code,
            400,
        )
        self.assertEqual(
            send(
                self.client,
                "/api/password",
                dict(oldPassword=STRONG, password=STRONG + "2"),
                **self.token(),
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get("/api/games").status_code, 200)
        self.assertEqual(send(self.client, "/api/logout", {}, **self.token()).status_code, 200)
        self.assertEqual(self.client.get("/api/games").status_code, 401)
        data = {"username": "MOCHI", "password": STRONG}
        self.assertEqual(send(self.client, "/api/login", data, **self.token()).status_code, 401)
        data["password"] += "2"
        self.assertEqual(send(self.client, "/api/login", data, **self.token()).status_code, 200)
        self.u.refresh_from_db()
        self.assertTrue(self.u.password.startswith("scrypt$"))

    def test_expired_reissued_and_bootstrap(self):
        code = issue(self.u)
        Ticket.objects.update(expires=timezone.now() - timedelta(seconds=1))
        self.assertEqual(
            send(self.client, "/api/activate", dict(token=code), **self.token()).status_code, 410
        )
        first = issue(self.u)
        second = issue(self.u, bootstrap=True)
        self.assertEqual(
            send(self.client, "/api/activate", dict(token=first), **self.token()).status_code, 410
        )
        self.assertEqual(
            send(self.client, "/api/activate", dict(token=second), **self.token()).status_code, 403
        )
        owner = User.objects.create_superuser("owner", password=None)
        key = issue(owner, bootstrap=True)
        with override_settings(LOCAL=False):
            self.assertEqual(
                send(self.client, "/api/activate", dict(token=key), **self.token()).status_code, 403
            )
        admin = send(self.client, "/api/activate", dict(token=key), **self.token()).json()
        self.assertEqual(admin["user"]["role"], "admin")
        self.assertTrue(admin["user"]["needsPassword"])
        changed = send(self.client, "/api/password", dict(password=STRONG), **self.token()).json()
        self.assertFalse(changed["user"]["needsPassword"])

    @override_settings(PASSWORD_HASHERS=FAST)
    def test_failed_login_throttle(self):
        for i in range(11):
            response = send(
                self.client, "/api/login", {"username": "mochi", "password": "guess"}, **self.token()
            )
            self.assertEqual(response.status_code, 401 if i < 10 else 429)


@override_settings(PASSWORD_HASHERS=FAST)
class Access(TestCase):
    def setUp(self):
        fixtures(self)

    def test_membership_and_financial_filtering(self):
        log = Job.objects.create(
            tenant=self.t,
            actor=self.owner,
            action="run",
            active=False,
            result="success",
            detail={"balanceChangeCents": -1, "message": "完成", "secret": "should-not-pass"},
        )
        visible = self.client.get("/api/games").json()
        self.assertNotIn("billing", visible)
        self.assertEqual([t["id"] for t in visible["games"]], [str(self.t.pk)])
        self.assertNotIn("deviceLabel", visible["games"][0])
        human = self.client.get(url(self.t))
        self.assertNotIn(b"12.34", human.content)
        self.assertNotIn(b"should-not-pass", human.content)
        self.assertNotIn("balanceChangeCents", human.json()["history"][0])
        self.assertNotIn("signature", human.json())
        self.assertEqual(self.admin.get("/api/games").json()["billing"]["balance"], "$12.34")
        self.assertEqual(self.admin.get(url(self.t)).json()["history"][0]["balanceChangeCents"], -1)
        self.assertEqual(self.admin.get(url(self.other)).json()["history"], [])
        self.assertEqual(self.admin.get(url(self.other)).json()["profile"]["stones"]["value"], 99)
        self.assertEqual(human.json()["history"][0]["job"], str(log.pk))

    def test_admin_overview_has_distinct_equipment_without_image_payloads(self):
        for number, t in enumerate((self.t, self.other), 1):
            t.profile = record(
                t.profile,
                dict(
                    deck={
                        "index": number,
                        "slots": [{"name": t.character, "thumb": "not-listed"}, {"name": None}],
                    },
                    sp={
                        "index": number + 1,
                        "slots": [{"name": "SP " + str(number), "thumb": "not-listed"}, {"name": None}],
                    },
                ),
                "device",
            )
            t.save()
        admin = self.admin.get("/api/games")
        self.assertNotIn(b"not-listed", admin.content)
        rows = {g["id"]: g["loadout"] for g in admin.json()["games"]}
        for number, t in enumerate((self.t, self.other), 1):
            row = rows[str(t.pk)]
            self.assertEqual((row["deck"], row["named"], row["ace"]), (number, 1, t.character))
            self.assertEqual((row["sp"], row["skills"]), (number + 1, ["SP " + str(number), None]))
            self.assertEqual(row["stpAt"], t.profile["stp"]["at"])
        self.assertNotIn("loadout", self.client.get("/api/games").json()["games"][0])

    def test_concurrent_status_is_scoped_and_contains_no_job_log(self):
        Job.objects.create(
            tenant=self.t,
            action="run",
            detail={
                "count": 4,
                "done": 2,
                "phase": "battle",
                "balanceChangeCents": -7,
                "events": [{"text": "not-in-list"}],
            },
        )
        Job.objects.create(tenant=self.other, action="sync", stop="stop", detail={"phase": "shutdown"})
        rows = {t["id"]: t for t in self.admin.get("/api/games").json()["games"]}
        self.assertEqual(rows[str(self.t.pk)]["work"]["phase"], "battle")
        self.assertEqual(rows[str(self.other.pk)]["work"]["phase"], "shutdown")
        self.assertEqual(rows[str(self.other.pk)]["work"]["stopping"], "stop")
        member = self.client.get("/api/games").json()["games"]
        self.assertEqual(len(member), 1)
        self.assertEqual(member[0]["busy"], "run")
        self.assertEqual(member[0]["work"], dict(count=4, done=2, phase="battle", stopping=""))

    def test_horizontal_and_vertical_access(self):
        for op in ("", "progress"):
            self.assertEqual(self.client.get(url(self.other, op)).status_code, 404)
        for op in ("manual", "settings", "cancel", "launch"):
            self.assertEqual(
                send(self.client, url(self.other, op), launch_data(self.other)).status_code, 404
            )
        self.assertEqual(self.client.post(url(self.other, "import"), {}).status_code, 404)
        self.assertEqual(self.client.post(url(self.t, "enrol"), {}).status_code, 403)
        for admin_only in ("/api/admin", "/api/admin/devices"):
            self.assertEqual(self.client.get(admin_only).status_code, 403)
        for post in ("/api/admin/users", "/api/admin/games"):
            self.assertEqual(send(self.client, post, {}).status_code, 403)
        self.assertFalse(Job.objects.exists())

    def test_read_only_and_disabled(self):
        self.grant.operate = False
        self.grant.save()
        self.assertFalse(self.client.get(url(self.t)).json()["canOperate"])
        for op in ("manual", "settings", "cancel", "launch"):
            self.assertEqual(send(self.client, url(self.t, op), launch_data(self.t)).status_code, 403)
        self.assertEqual(self.client.post(url(self.t, "import"), {}).status_code, 403)
        self.t.enabled = False
        self.t.save()
        self.assertEqual(self.client.get(url(self.t)).status_code, 404)
        self.assertEqual(self.client.get("/api/games").json()["games"], [])
        self.assertFalse(self.admin.get(url(self.t)).json()["canOperate"])
        self.assertEqual(send(self.admin, url(self.t, "launch"), launch_data(self.t)).status_code, 403)

    def test_invite_roles_and_revocation(self):
        target = {
            "username": "Pudding",
            "role": "user",
            "active": True,
            "tenants": [{"id": str(self.other.pk), "operate": False}],
        }
        created = send(self.admin, "/api/admin/users", target).json()
        self.assertTrue(created["invite"].startswith(settings.ORIGIN + "/#invite="))
        self.assertNotIn(created["invite"], self.admin.get("/api/admin").content.decode())
        user = User.objects.get(pk=created["user"]["id"])
        self.assertFalse(user.has_usable_password())
        target.update(id=user.pk)
        observer = Client()
        observer.force_login(user)
        self.assertEqual(observer.get(url(self.t)).status_code, 404)
        self.assertFalse(observer.get(url(self.other)).json()["canOperate"])
        target.update(role="admin", tenants=[])
        self.assertEqual(send(self.admin, "/api/admin/users", target).status_code, 200)
        self.assertEqual(observer.get("/api/admin").status_code, 401)
        target.update(id=self.owner.pk, active=False)
        self.assertEqual(send(self.admin, "/api/admin/users", target).status_code, 400)
        target.update(id=self.u.pk, role="user")
        self.assertEqual(send(self.admin, "/api/admin/users", target).status_code, 200)
        self.assertEqual(self.client.get(url(self.t)).status_code, 401)
        self.assertFalse(self.u.memberships.exists())

    def test_create_modify_and_no_binding_overpost(self):
        fields = {"name": "West", "character": "Hana", "limit": 3, "enabled": True}
        for key in ("device", "profile", "signature", "original", "label", "role"):
            self.assertEqual(send(self.admin, "/api/admin/games", {**fields, key: "x"}).status_code, 400)
        t = send(self.admin, "/api/admin/games", fields).json()
        empty = Tenant.objects.get(pk=t["id"])
        self.assertFalse(t["linked"])
        self.assertEqual(empty.profile, {})
        self.assertEqual(empty.jobs.count(), 0)
        self.assertFalse(empty.device)
        self.assertFalse(empty.signature)
        self.assertFalse(empty.members.exists())
        self.assertEqual(send(self.admin, "/api/admin/games", fields).status_code, 409)
        fields.update(id=t["id"], revision=1, limit=2)
        self.assertEqual(send(self.admin, "/api/admin/games", fields).status_code, 200)
        self.assertEqual(send(self.admin, "/api/admin/games", fields).status_code, 409)
        self.assertEqual(self.admin.get(url(empty)).json()["limit"], 2)

    def test_specific_status_and_versioned_strategy(self):
        values = {
            "level": 26,
            "stp": 121,
            "capacity": 91,
            "stones": 340,
            "paidStones": 55,
            "deck": {"index": 3, "slots": ["Foo", "Bar"] + [None] * 11},
            "sp": {"index": 2, "slots": ["スキル絶対発動", None, None, None, None]},
        }
        saved = send(self.client, url(self.t, "manual"), dict(revision=1, values=values))
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(
            send(self.client, url(self.t, "manual"), dict(revision=1, values=values)).status_code, 409
        )
        self.assertEqual(
            send(self.client, url(self.t, "manual"), dict(revision=2, values={"stp": -1})).status_code,
            400,
        )
        self.assertEqual(
            send(self.client, url(self.t, "manual"), dict(revision=2, values={"stones": 0})).status_code,
            400,
        )
        data = self.client.get(url(self.t)).json()
        self.assertEqual(data["modes"], ["off"])
        self.assertEqual(data["profile"]["stp"]["value"], 121)
        self.assertEqual(data["profile"]["stones"]["source"], "manual")
        self.assertEqual(data["profile"]["deck"]["value"]["slots"][0]["name"], "Foo")
        self.assertEqual(data["profile"]["sp"]["value"]["index"], 2)
        self.assertEqual(self.admin.get(url(self.other)).json()["profile"]["stp"]["value"], 90)
        prefs = dict(id="blue", count=2, sp="off", revision=2)
        for k, v in (
            ("sp", "absolute"),
            ("id", "ranma-oni"),
            ("count", 4),
            ("count", True),
            ("count", 0),
            ("id", {}),
        ):
            self.assertEqual(
                send(self.client, url(self.t, "settings"), {**prefs, k: v}).status_code, 400
            )
        self.assertEqual(send(self.client, url(self.t, "settings"), prefs).status_code, 200)
        self.assertEqual(self.admin.get(url(self.t)).json()["prefs"]["id"], "blue")
        self.assertEqual(self.admin.get(url(self.other)).json()["prefs"]["id"], "grass")

    @patch("portal.recovery.executable", return_value=Path("/mock/codex-proxy"))
    def test_recovery_is_a_local_admin_job_choice(self, executable):
        self.assertEqual(
            self.admin.get(url(self.t)).json()["router"],
            {"engine": "local", "codex": True, "defaultCodex": False},
        )
        self.assertFalse(self.client.get(url(self.t)).json()["router"]["codex"])
        for actor, action, value in [
            (self.admin, "link", True),
            (self.admin, "preview", True),
            (self.admin, "refresh", True),
            (self.client, "sync", True),
            (self.client, "events", True),
            (self.client, "run", True),
            (self.admin, "run", 1),
            (self.admin, "sync", "false"),
        ]:
            data = launch_data(self.t, action, confirmed=True, codexRecovery=value)
            self.assertEqual(send(actor, url(self.t, "launch"), data).status_code, 403)
        with override_settings(LOCAL=False):
            self.assertFalse(self.admin.get(url(self.t)).json()["router"]["codex"])
            data = launch_data(self.t, "events", confirmed=True, codexRecovery=True)
            self.assertEqual(send(self.admin, url(self.t, "launch"), data).status_code, 403)
        self.assertFalse(Job.objects.exists())

    def test_agent_operators_and_log_ownership(self):
        from drapo.agent_trace import Trace

        log_url = url(self.t, "recoveries")
        j = Job.objects.create(tenant=self.t, action="run", active=False)
        foreign = Job.objects.create(tenant=self.other, action="run", active=False)

        def trace(job):
            case = Trace(
                self.t.folder / "recovery",
                job=job.pk,
                operation="run",
                reason="menu_stalled",
                window={},
                route="home",
                targets={},
                png=b"masked",
                mode="control",
                context={},
            )
            case.add("decision", scene="notice", choice="stop")
            case.close("stop")

        trace(foreign)
        trace(j)
        self.assertEqual(self.client.get(log_url).status_code, 403)
        self.assertEqual(self.admin.get(log_url, {"job": str(foreign.pk)}).status_code, 404)
        self.assertEqual(self.admin.get(log_url, {"before": "../../unrelated"}).status_code, 400)
        self.assertEqual(self.admin.get(log_url, {"job": "wrong"}).status_code, 400)
        rows = self.admin.get(log_url).json()["cases"]
        self.assertEqual([item["job"] for item in rows], [str(j.pk)])
        self.assertFalse(rows[0]["verified"])
        for _ in range(21):
            trace(j)
        data = self.admin.get(log_url, {"job": str(j.pk)}).json()
        self.assertEqual(len(data["cases"]), 20)
        page2 = self.admin.get(log_url, {"job": str(j.pk), "before": data["cursor"]}).json()
        self.assertEqual(len(page2["cases"]), 2)
        self.assertIsNone(page2["cursor"])
        self.assertEqual(len({item["id"] for item in data["cases"] + page2["cases"]}), 22)
        for flag in (
            {"agentActions": True},
            {"agentLimit": 2},
            {"codexRecovery": True, "agentActions": 1},
            {"codexRecovery": True, "agentLimit": 4},
            {"codexRecovery": True, "agentLimit": True},
        ):
            data = launch_data(self.t, "run", confirmed=True, **flag)
            self.assertEqual(send(self.admin, url(self.t, "launch"), data).status_code, 400)
        data = launch_data(self.t, "run", confirmed=True, codexRecovery=True, agentActions=True)
        self.assertEqual(send(self.client, url(self.t, "launch"), data).status_code, 403)

    def test_launch_and_database_guards(self):
        for who, action in ((self.client, "sync"), (self.admin, "run"), (self.admin, "preview")):
            for key in ("knownResources", "restartOnError"):
                self.assertEqual(
                    send(
                        who,
                        url(self.t, "launch"),
                        launch_data(self.t, action, confirmed=True, **{key: True}),
                    ).status_code,
                    403,
                )
        for action in ("sync", "refresh", "run"):
            r = send(self.client, url(self.t, "launch"), launch_data(self.t, action, confirmed=True))
            self.assertEqual(r.status_code, 409)
        self.t.device = "phone"
        self.t.label = "label"
        self.t.signature = b"notanimage"
        self.t.save()
        for action in ("sync", "run"):
            self.assertEqual(
                send(self.client, url(self.t, "launch"), launch_data(self.t, action)).status_code, 400
            )
        self.assertEqual(send(self.client, url(self.t, "cancel"), {"job": []}).status_code, 404)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Tenant.objects.create(name="new", device="phone")
        j = Job.objects.create(action="preview", tenant=self.t)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Job.objects.create(action="preview", tenant=self.t)
        self.assertEqual(
            send(
                self.admin, url(self.other, "cancel"), {"job": str(j.pk), "action": "stop"}
            ).status_code,
            404,
        )
        jobs.recover()
        j.refresh_from_db()
        self.assertFalse(j.active)
        self.assertEqual(j.result, "error")

    def test_upload_headers(self):
        with self.assertRaises(Problem):
            dimensions(b"not a real image")
        self.t.signature = b"x"
        self.t.save()
        self.assertEqual(
            send(self.client, url(self.t, "manual"), dict(revision=1, values={"stp": 0})).status_code,
            409,
        )


class WorkerTests(TransactionTestCase):
    def setUp(self):
        fixtures(self)
        assert settings.TESTING
        self.entered = Event()

    def tearDown(self):
        for runner, thread in list(jobs.registry.values()):
            runner.stop.set()
            thread.join(8)
        self.assertFalse(jobs.registry)

    def wait(self, pk):
        for _ in range(120):
            item = Job.objects.get(pk=pk)
            if not item.active and item.pk not in jobs.registry:
                return item
            time.sleep(0.05)
        self.fail("Task not settled")

    def hold(self, runner, key):
        runner.update("開始核對", phase="preview")
        self.entered.set()
        if runner.stop.wait(5):
            return "stopped", "已取消"
        return "error", "Stop not received"

    def test_idempotency_cancel_bound_to_tenant(self):
        d = launch_data(self.t)
        with patch.object(jobs.Runner, "preview", lambda runner, key: self.hold(runner, key)):
            result = send(self.client, url(self.t, "launch"), d).json()
            self.assertTrue(self.entered.wait(2))
            self.assertEqual(send(self.client, url(self.t, "launch"), d).json()["job"], result["job"])
            self.assertEqual(
                send(self.admin, url(self.t, "launch"), launch_data(self.t)).status_code, 409
            )
            self.assertEqual(
                self.client.get(url(self.t, "progress")).json()["active"]["job"], result["job"]
            )
            for tenant, how, status in (
                (self.other, "stop", 404),
                (self.t, "finish", 409),
                (self.t, "stop", 200),
            ):
                r = send(self.admin, url(tenant, "cancel"), {"job": result["job"], "action": how})
                self.assertEqual(r.status_code, status)
            settled = self.wait(result["job"])
            self.assertEqual(settled.result, "stopped")
            self.assertEqual(send(self.client, url(self.t, "launch"), d).json()["job"], result["job"])
        self.assertEqual(self.t.jobs.count(), 1)
        self.assertEqual(self.t.jobs.get().detail["events"][-1]["text"], "開始核對")
        self.assertFalse(self.other.jobs.exists())

    def test_concurrent_submissions_and_revoke(self):
        submitted = []
        go = Event()

        def request(client):
            try:
                go.wait(3)
                r = send(client, url(self.t, "launch"), launch_data(self.t))
                submitted.append(r.status_code)
            finally:
                connections.close_all()

        second = Client()
        second.force_login(self.u)
        with patch.object(jobs.Runner, "preview", lambda runner, key: self.hold(runner, key)):
            threads = [Thread(target=request, args=(client,)) for client in (self.client, second)]
            for thread in threads:
                thread.start()
            go.set()
            for thread in threads:
                thread.join(6)
            self.assertEqual(sorted(submitted), [200, 409])
            self.assertTrue(self.entered.wait(2))
            data = dict(id=self.u.pk, role="user", active=True, tenants=[])
            self.assertEqual(send(self.admin, "/api/admin/users", data).status_code, 200)
            self.assertEqual(self.wait(self.t.jobs.get().pk).result, "stopped")
            self.assertEqual(self.client.get(url(self.t)).status_code, 404)

    def test_four_tenants_preview_isolation(self):
        players = [self.t, self.other] + [
            Tenant.objects.create(name="slot" + str(i), character="Unit" + str(i)) for i in (3, 4)
        ]

        def preview(runner, key):
            runner.update(runner.tenant.character, phase="preview")
            if self.entered.wait(5):
                return "success", "完成"
            return "error", "Timed out"

        with patch.object(jobs.Runner, "preview", preview):
            for t in players:
                self.assertEqual(send(self.admin, url(t, "launch"), launch_data(t)).status_code, 200)
            self.assertEqual(Job.objects.filter(active=True).count(), 4)
            self.entered.set()
            for t in players:
                j = self.wait(t.jobs.get().pk)
                self.assertEqual(j.result, "success")
                self.assertEqual(j.detail["events"][-1]["text"], t.character)
                self.assertEqual(len(list((t.folder / "dashboard").glob("session-*.json"))), 1)

    def test_no_lease_when_busy_or_unconfirmed(self):
        self.t.signature = b"x"
        self.t.device = "not-real"
        self.t.label = "not-real"
        self.t.save()
        for index in range(4):
            q = Tenant.objects.create(name="active" + str(index), character="c")
            Job.objects.create(action=("sync" if index % 2 == 0 else "run"), tenant=q)
        for action in ("sync", "run"):
            d = launch_data(self.t, action, confirmed=True)
            self.assertEqual(send(self.client, url(self.t, "launch"), d).status_code, 409)
        self.assertFalse(self.t.jobs.exists())
        jobs.recover()
        self.assertEqual(Tenant.objects.filter(phone_state__state="unknown").count(), 4)

    def test_admin_diagnosis_is_one_job_only_and_logs_no_pixels_or_text(self):
        self.t.signature = b"x"
        self.t.device = "fake"
        self.t.label = "sim"
        self.t.save()

        def simulated(runner, key, count, sp, when):
            # Exercise the real activation checks in a mock live job. The
            # provider, phone, local OCR and external process are never used.
            import numpy as np

            image = np.zeros((1200, 540, 3), np.uint8)
            for _ in range(3):
                mode = runner.router.recover(image, verify=lambda: True)
            runner.status("off")
            return "incomplete", mode

        with (
            patch.object(jobs.Runner, "live", simulated),
            patch.object(jobs.recovery, "notice_image", return_value=b"private-png"),
            patch.object(jobs.recovery, "executable", return_value=Path("/mock/codex-proxy")),
            patch.object(jobs.recovery, "_ask", return_value="maintenance") as ask,
            override_settings(TESTING=False),
        ):
            for enabled in (True, False):
                self.t.refresh_from_db()
                d = launch_data(self.t, "run", confirmed=True, codexRecovery=enabled)
                result = send(self.admin, url(self.t, "launch"), d, HTTP_HOST=settings.ORIGIN_HOST)
                self.assertEqual(result.status_code, 200, result.content[:160])
                item = self.wait(result.json()["job"])
                data = jobs.job_info(item, True)
                self.assertEqual(data["message"], "stop")
                self.assertEqual(data["routes"].get("codex", 0), int(enabled))
                self.assertEqual(data.get("recovery"), "maintenance" if enabled else None)
                self.assertNotIn("private-png", str(item.detail))
                self.assertEqual(data["route"]["source"], "local")
                self.assertNotIn("confidence", data["route"])
            ask.assert_called_once()

    def test_progress_profile_and_revision_after_powerdown(self):
        self.t.signature = b"x"
        self.t.device = "fake"
        self.t.label = "sim"
        self.t.save()

        def simulated(runner, key, count, sp, when):
            runner.status("idle", balance="$12.34")
            runner.status("boot")
            runner.status("login")
            runner.report(stamina=14, capacity=21)
            runner.report(page="depart")
            self.entered.set()
            if not runner.finish.wait(4):
                return "error", "no finish"
            runner.status("shutdown")
            runner.status("off")
            runner.status("balance", balance="$12.32")
            return "stopped", "本輪完成"

        with patch.object(jobs.Runner, "live", simulated):
            d = launch_data(self.t, "run", confirmed=True, count=3)
            result = send(self.client, url(self.t, "launch"), d).json()
            self.assertTrue(self.entered.wait(3))
            self.assertEqual(
                send(
                    self.admin, url(self.t, "cancel"), dict(job=result["job"], action="finish")
                ).status_code,
                200,
            )
            self.assertEqual(self.wait(result["job"]).result, "stopped")
        data = self.client.get(url(self.t)).json()
        self.assertEqual(data["revision"], 2)
        self.assertEqual(data["profile"]["stp"]["value"], 14)
        self.assertTrue(data["profile"]["stp"]["beforeBattle"])
        self.assertNotIn("balanceChangeCents", data["history"][0])
        self.assertEqual(data["phone"]["state"], "stopped")
        self.assertEqual(self.admin.get(url(self.t)).json()["history"][0]["balanceChangeCents"], -2)
        self.assertEqual(self.other.revision, 1)
        self.assertEqual(
            send(self.client, url(self.t, "launch"), {**d, "nonce": str(uuid4())}).status_code, 409
        )


class LoadoutTests(TestCase):
    def test_slot_validation(self):
        def known(*items):
            return {"slots": [{"slot": i, "id": name} for i, name in enumerate(items, 1)]}

        sample_sp = known("absolute", "unknown", "fifty", "shuffle3")
        self.assertEqual(modes(record({}, dict(sp=sample_sp), "manual")), ["off"])
        self.assertEqual(modes(record({}, dict(sp=sample_sp), "device")), ["off", "absolute", "both"])
        for items in [
            ("unknown", "unknown", "absolute"),
            ("absolute", "absolute", "shuffle3"),
            ("card_up", "fifty", "empty", "empty", "absolute"),
        ]:
            self.assertEqual(modes(record({}, dict(sp=known(*items)), "import")), ["off"])

    def test_older_observations_do_not_replace_new(self):
        start = record({}, dict(stp=47, stones=0), "device", "2026-09-01T00:00:00+00:00")
        mixed = record(start, dict(level=7, stp=99), "import", "2026-08-01T00:00:00+00:00")
        self.assertEqual(value(mixed, "stp"), 47)
        self.assertEqual(value(mixed, "level"), 7)
        self.assertEqual(value(mixed, "stones"), 0)
        self.assertIsNone(value(mixed, "gold"))
        self.assertNotIn("level", start)


@skipUnless(ORIGINAL, "Local private test captures not present")
class LocalScreens(TestCase):
    def setUp(self):
        self.identity = Identity.sora()

    def test_full_route_character_guard_and_mismatch(self):
        from drapo.quests import select_route, read
        from drapo.route import known_route

        for key in ("green", "ranma-easy"):
            route = select_route(known_route("private/pve", "local"), key, preview=True)
            self.identity.replace_names(route)
            for step in route.steps:
                im = read(route.samples[step])
                frame = Frame(im, PACKAGE, 1080, 2400)
                self.assertEqual(route.match(frame)[0], step)
                im[35:55, 18:126] = 0
                self.assertIsNone(route.match(frame))

    def test_sync_sequence_full_with_transition(self):
        class Recorded:
            name = "example"
            path = "/devices/example"
            seq = 25
            transitional = True

            def __init__(self):
                self.actions = []
                self.names = [
                    "home",
                    "cardA",
                    "main",
                    "deck2",
                    "deck3",
                    "home",
                    "cardsAgain",
                    "spLatest",
                ]

            def observe(self):
                n = self.names[len(self.actions)]
                self.seq += 1
                if len(self.actions) == 5 and self.transitional:
                    n = "back"
                    self.transitional = False
                return Frame(sample(n).copy(), PACKAGE, 1080, 2400, self.seq)

            def call(self, method, path, payload):
                assert path == self.path + "/action" and payload == dict(op="app_info", package=PACKAGE)
                return {"data": {"foreground": True}}

            def act(self, action, *, frame):
                assert frame.seq == self.seq
                self.actions.append(action)
                self.seq += 1
                return {"seq": self.seq}

        visit = Visit(self.identity, lambda *args, **kwargs: None)
        visit.phone = Recorded()
        visit.guard = Event()
        with patch("portal.sync.time.sleep"):
            visit.collect()
        self.assertEqual(
            [a["op"] for a in visit.phone.actions], ["tap", "tap", "swipe", "swipe", "tap", "tap", "tap"]
        )
        self.assertEqual(len(visit.images), 5)
        visitor = Recorded()
        visit.phone = visitor
        first = visit.see("home")
        visitor.seq += 1
        with self.assertRaises(Unrecognized):
            visit.move("cards", first)
        self.assertEqual(visitor.actions, [])

    def test_split_row_needs_matching_deck_artwork_and_consistent_name(self):
        from .game import split_card

        a, b = sample("main"), sample("deck2")
        with patch("portal.game.read_rows") as ocr:
            conflict = b.copy()
            conflict[180:280, 30:479] = 0
            self.assertIsNone(split_card((a, 931), (conflict, 423)))
            self.assertIsNone(split_card((a, 931), (b, 555)))
            blank = b.copy()
            blank[324:414, 24:101] = 0
            self.assertIsNone(split_card((a, 931), (blank, 423)))
            no_button = b.copy()
            no_button[345:407, 383:498] = 0
            self.assertIsNone(split_card((a, 931), (no_button, 423)))
            ocr.assert_not_called()
            ocr.return_value = ["サハギン(N)", "テスト(N)", "サハギン(N)", "サハギン(N)", "サハギン(N)"]
            self.assertIsNone(split_card((a, 931), (b, 423)))
            ocr.return_value = ["サハギン(N)", "", "", "", ""]
            self.assertIsNone(split_card((a, 931), (b, 423)))

    @skipUnless(Path("private/web-login-check.png").exists(), "Local update prompt not present")
    def test_resource_download_requires_explicit_opt_in_and_exact_prompt(self):
        from .update import resource_prompt

        im = cv.imread("private/web-login-check.png")
        frame = Frame(im, PACKAGE, 1080, 2400, 90)
        self.assertEqual(resource_prompt(frame)[0], "asset20")
        wrong = im.copy()
        wrong[562:583, 301:311] = 0
        self.assertEqual(resource_prompt(Frame(wrong, PACKAGE, 1080, 2400)), ("unknown_size", None))
        self.assertIsNone(resource_prompt(Frame(im, "wrong.package", 1080, 2400)))
        for other in ("main", "home", "spLatest", "deck3"):
            self.assertIsNone(resource_prompt(Frame(sample(other), PACKAGE, 1080, 2400)))
        route = SimpleNamespace(steps=("dungeon", "stage", "depart"), match=lambda frame: None)
        args = SimpleNamespace(calibrated=route, report=lambda **d: None)
        from unittest.mock import Mock

        for allowed in (False, True):
            visit = Visit(self.identity, lambda *a, **k: None, allow_resource=allowed)
            visit.args = args
            visit.guard = Event()
            visit.phone = Mock()
            visit.frame = Mock(return_value=frame)
            visit.pause = Mock()
            visit.phone.act.return_value = {"seq": frame.seq + 1}
            timer = iter(range(0, 1000, 2))
            with (
                patch("portal.sync.require_foreground"),
                patch("portal.sync.time.monotonic", side_effect=lambda: next(timer)),
                self.assertRaises(Unrecognized) as e,
            ):
                visit.reach_home()
            self.assertIn("已確認資源下載" if allowed else "需要 20 MB", str(e.exception))
            self.assertEqual(visit.phone.act.call_count, int(allowed))

    @skipUnless(Path("private/web-sync-stage-06.png").exists(), "Local alternate download not present")
    def test_new_size_is_reported_and_does_not_inherit_consent_for_an_unknown_size(self):
        from .update import resource_prompt
        from unittest.mock import Mock

        im = cv.imread("private/web-sync-stage-06.png")
        known = Frame(im, PACKAGE, 1080, 2400, 51)
        self.assertEqual(resource_prompt(known)[0], "asset21")
        different = im.copy()
        different[561:585, 296:322] = 0
        unknown = Frame(different, PACKAGE, 1080, 2400, 52)
        self.assertEqual(resource_prompt(unknown), ("unknown_size", None))
        for allowed, frame, reason in ((False, known, "需要 21 MB"), (True, unknown, "大小未能核對")):
            visit = Visit(self.identity, Mock(), allow_resource=allowed)
            visit.frame = Mock(return_value=frame)
            visit.phone = Mock()
            with self.assertRaisesRegex(Unrecognized, reason):
                visit.reach_home()
            visit.phone.act.assert_not_called()

        # Even the recognized 21 MB prompt must still match at the second
        # observation. If it changes, never reuse the earlier button.
        visit = Visit(self.identity, Mock(), allow_resource=True)
        visit.frame = Mock(side_effect=[known, unknown, unknown])
        visit.phone = Mock()
        visit.pause = Mock()
        with self.assertRaisesRegex(Unrecognized, "大小未能核對"):
            visit.reach_home()
        visit.phone.act.assert_not_called()

    @skipUnless(Path("private/web-data-ready.png").exists(), "Local progress screen not present")
    def test_download_progress_only_on_verified_loading_screen(self):
        from .update import download_progress

        im = cv.imread("private/web-data-ready.png")
        self.assertIn(download_progress(Frame(im, PACKAGE, 1080, 2400)), range(49, 62))
        self.assertIsNone(download_progress(Frame(im, "other.package", 1080, 2400)))
        self.assertIsNone(download_progress(Frame(im, PACKAGE, 1080, 2320)))
        for name in ("home", "main", "spLatest"):
            wrong = sample(name).copy()
            wrong[1074:1082] = im[1074:1082]
            self.assertIsNone(download_progress(Frame(wrong, PACKAGE, 1080, 2400)))
        im[1074:1082] = 0
        self.assertIsNone(download_progress(Frame(im, PACKAGE, 1080, 2400)))

    def test_slow_progress_extends_wait_but_not_an_idle_or_rewinding_bar(self):
        from unittest.mock import Mock

        for scenario, expect_home in (
            ("moving", True),
            ("frozen", False),
            ("rewind", False),
            ("too_long", False),
        ):
            messages = []
            visit = Visit(self.identity, lambda message, **kwargs: messages.append((message, kwargs)))
            visit.frame = Mock(return_value=SimpleNamespace(seq=1))
            visit.phone = Mock()
            seconds = 0

            def pause(delay):
                nonlocal seconds
                seconds += delay

            def reading(frame):
                if scenario == "moving":
                    return 20 + seconds // 10
                if scenario == "too_long":
                    return 20 + seconds // 15
                return 45 if scenario == "frozen" or seconds % 8 == 0 else 36

            visit.pause = pause
            visit.identify = lambda f: (
                "home" if seconds >= 220 and scenario != "too_long" else None,
                None,
            )
            with (
                patch("portal.sync.time.monotonic", side_effect=lambda: seconds),
                patch("portal.sync.download_progress", side_effect=reading),
            ):
                if expect_home:
                    visit.reach_home()
                    self.assertEqual(visit.home_seq, 1)
                    self.assertGreater(seconds, 130)
                else:
                    with self.assertRaisesRegex(Unrecognized, "下載進度"):
                        visit.reach_home()
                    self.assertLessEqual(seconds, 414 if scenario == "too_long" else 134)
            self.assertTrue(messages)
            self.assertTrue(all(d["phase"] == "download" for _, d in messages))
            visit.phone.act.assert_not_called()

    @skipUnless(Path("private/web-login-after.png").exists(), "Local error screen not present")
    def test_download_error_and_recovery(self):
        from unittest.mock import Mock
        from .update import download_error
        from drapo.quests import select_route
        from drapo.route import known_route

        route = self.identity.replace_names(
            select_route(known_route("private/pve", "test"), "grass", preview=True)
        )
        error = Frame(cv.imread("private/web-login-after.png"), PACKAGE, 1080, 2400, 1)
        home = Frame(sample("home"), PACKAGE, 1080, 2400, 2)
        self.assertTrue(download_error(error))
        self.assertFalse(download_error(home))
        for enabled, successful in ((False, False), (True, False), (True, True)):
            visit = Visit(self.identity, lambda *a, **k: None, allow_restart=enabled)
            visit.args = SimpleNamespace(calibrated=route)
            visit.guard = Event()
            visit.phone = Mock(path="/mock")
            visit.frame = Mock(
                side_effect=lambda *args: home if successful and visit.phone.act.called else error
            )
            visit.pause = Mock()
            timer = iter(range(0, 1000, 2))
            with (
                patch("portal.sync.require_foreground"),
                patch("portal.sync.time.monotonic", side_effect=lambda: next(timer)),
            ):
                if successful:
                    visit.reach_home()
                    self.assertEqual(visit.home_seq, 2)
                else:
                    with self.assertRaisesRegex(Unrecognized, "資料下載失敗"):
                        visit.reach_home()
            self.assertEqual(visit.phone.call.call_count, int(enabled))
            self.assertEqual(visit.phone.act.call_count, int(enabled))
            if enabled:
                visit.phone.call.assert_called_once_with(
                    "POST", "/mock/action", dict(op="close_app", package=PACKAGE)
                )
                visit.phone.act.assert_called_once_with(dict(op="open_app", package=PACKAGE))

    def test_full_sync_sparse_login_reaches_equipment(self):
        from drapo.quests import select_route
        from drapo.route import known_route

        route = self.identity.replace_names(
            select_route(known_route("private/pve", "test"), "green", preview=True)
        )

        class Simulated:
            name = "sample"
            path = "/sample"
            seq = 1
            actions = []
            names = ["home", "cardA", "main", "deck2", "deck3", "home", "cardsAgain", "spLatest"]

            def call(self, method, path, payload):
                assert method == "POST"
                if payload["op"] == "ip_check":
                    return {"data": {"ok": True}}
                assert payload == dict(op="app_info", package=PACKAGE)
                return {"data": {"foreground": True}}

            def act(self, action, *, frame=None):
                if action["op"] == "open_app":
                    assert not self.actions and action["package"] == PACKAGE
                    return
                assert self.seq == frame.seq
                self.actions.append(action)
                self.seq += 1
                return dict(seq=self.seq)

            def observe(self):
                self.seq += 1
                return Frame(sample(self.names[len(self.actions)]).copy(), PACKAGE, 1080, 2400, self.seq)

        visit = Visit(self.identity, lambda *args, **kwargs: None)
        args = SimpleNamespace(calibrated=route, report=lambda **data: None)
        with patch.object(visit, "pause"), patch("portal.sync.time.sleep"):
            count = asyncio.run(visit(Simulated(), args, Event()))
        self.assertEqual(count, 1)
        self.assertEqual(len(visit.images), 5)
        self.assertEqual(len(visit.phone.actions), 7)

    def test_multipart_identity_and_retention(self):
        fixtures(self)
        self.t.signature = self.identity.raw
        self.t.save()

        def request(data):
            file = SimpleUploadedFile("../outside.png", data, content_type="image/png")
            return self.client.post(url(self.t, "import"), dict(type="profile", files=file, revision=1))

        self.assertEqual(request(b"invalid").status_code, 400)
        im = sample("home").copy()
        im[35:55, 18:126] = 0
        self.assertEqual(request(cv.imencode(".png", im)[1].tobytes()).status_code, 400)
        self.assertFalse(list(self.t.folder.iterdir()))
        with patch("portal.game.header", return_value=dict(stp=61, capacity=44)):
            self.assertEqual(request(cv.imencode(".png", sample("home"))[1].tobytes()).status_code, 200)
        self.t.refresh_from_db()
        self.assertEqual(value(self.t.profile, "stp"), 61)
        self.assertEqual(self.t.profile["stp"]["source"], "import")
        self.assertFalse(list(self.t.folder.iterdir()))

    def test_duplicate_binding_fails(self):
        fixtures(self)
        self.t.signature = self.identity.raw
        self.t.save()
        image = SimpleUploadedFile("home.png", cv.imencode(".png", sample("home"))[1].tobytes())
        with (
            patch("portal.imports.available", return_value={"token": ("fake", "fake")}),
            patch("portal.imports.matches_name", return_value=True),
            patch("portal.imports.observe", return_value={"stp": 42}),
        ):
            res = self.admin.post(
                url(self.other, "enrol"), dict(device="token", revision=1, files=image)
            )
        self.assertEqual(res.status_code, 409)
        self.other.refresh_from_db()
        self.assertIsNone(self.other.device)

    def test_skill_rows_swap_require_witness(self):
        from drapo.skills import SkillReader
        from scripts.check_sp_turns import image

        reader = SkillReader()
        im = image("0399686")
        self.assertIsNotNone(reader.selection(im, "absolute"))
        reader.set_equipped(["absolute", "fifty", "card_up", "shuffle3"])
        self.assertIsNone(reader.selection(im, "absolute"))
        moved = im.copy()
        for a, b in [(96, 218), (218, 96)]:
            moved[b - 25 : b + 32, 400:] = im[a - 25 : a + 32, 400:]
        self.assertEqual(reader.selection(moved, "absolute"), dict(op="tap", x=932, y=204))
        reader.set_equipped(["absolute", "unknown", "unknown", "unknown"])
        self.assertIsNone(reader.selection(moved, "absolute"))
        self.assertIsNone(reader.selection(moved, "fifty"))


class Inventory(TestCase):
    @override_settings(TESTING=False)
    def test_existing_stored_device_without_kind(self):
        from .imports import available

        Tenant.objects.create(name="first", device="bound", character="a")
        rows = [
            dict(name=name, label=label, state=state, stored=True)
            for name, label, state in (
                ("bound", "alpha", "stopped"),
                ("x", "beta", "stopped"),
                ("y", "gamma", "running"),
                ("z", "delta", "stopped"),
                ("u", "delta", "stopped"),
            )
        ]
        rows.append(dict(kind="physical", label="manual", name="own", state="stopped", stored=True))
        with (
            patch("portal.imports.Clousd") as client,
            patch("portal.imports.api_key", return_value="offline"),
        ):
            client.return_value.devices.return_value = rows
            result = available()
        self.assertEqual(list(result.values()), [("x", "beta")])
        self.assertNotIn("x", list(result))


@skipUnless(ORIGINAL and os.getenv("DRAPO_TEST_VISION") == "1", "Opt in to local Apple Vision")
class VisionImports(TestCase):
    def setUp(self):
        fixtures(self)
        self.t.signature = Identity.sora().raw
        self.t.character = "Sora"
        self.t.save()

    def test_notice_mask_removes_game_background_while_retaining_only_notice(self):
        import numpy as np
        from scripts.check_recovery import sample as test_notice
        from .recovery import notice_image

        home = sample("home").copy()
        self.assertIsNone(notice_image(home))
        home[377:590] = test_notice()[377:590]
        png = notice_image(home)
        self.assertIsNotNone(png)
        pixels = cv.imdecode(np.frombuffer(png, np.uint8), cv.IMREAD_GRAYSCALE)
        self.assertTrue(pixels[230:340].any())
        self.assertFalse(pixels[:210].any() or pixels[340:].any())

    def test_equipment_and_home(self):
        from .game import SAMPLES
        from .imports import matches_name

        self.assertTrue(matches_name(sample("home"), "Sora"))
        self.assertFalse(matches_name(sample("home"), "Another"))
        files = [
            SimpleUploadedFile(n + ".png", (SAMPLES / (n + ".png")).read_bytes())
            for n in ("home", "main", "deck2", "deck3", "spLatest")
        ]
        response = self.client.post(url(self.t, "import"), dict(type="profile", files=files, revision=1))
        self.assertEqual(response.status_code, 200, response.content[:180])
        data = self.client.get(url(self.t)).json()
        self.assertEqual(data["modes"], ["off", "absolute", "both"])
        self.assertEqual(data["stp"], 66)
        self.assertEqual(data["capacity"], 44)
        self.assertEqual(data["stones"], 0)
        slots = value(data["profile"], "deck")["slots"]
        self.assertEqual(slots[0]["name"], "魔女っ子フラメ")
        self.assertEqual(len(slots), 13)
        self.assertEqual(sum(bool(s.get("thumb")) for s in slots), 13)
        self.assertEqual(slots[5]["name"], "サハギン")
        self.assertTrue(slots[5]["partial"] and slots[5]["review"])
        self.assertEqual(value(data["profile"], "sp")["slots"][2]["id"], "absolute")
        self.assertFalse(list(self.t.folder.iterdir()))

    def test_real_activity_ownership(self):
        from drapo.registration import learn

        folder = Path("private/quests/event")
        files = [
            SimpleUploadedFile(n + ".png", (folder / (n + ".png")).read_bytes())
            for n in ("info", "beginner", "levels", "list")
        ]

        def dated(*args, **kwargs):
            return learn(*args, now=datetime(2026, 12, 14, tzinfo=utc_clock.utc), **kwargs)

        with patch("portal.imports.learn", side_effect=dated):
            result = self.client.post(
                url(self.t, "import"), dict(type="activity", files=files, revision=1)
            )
        self.assertEqual(result.status_code, 200, result.content[:180])
        key = result.json()["selected"]
        self.assertTrue(key.startswith("evt-"))
        self.assertEqual(jobs.catalogue_for(self.t)[key].stp, 24)
        self.assertNotIn(key, jobs.catalogue_for(self.other))
        self.assertEqual(
            send(
                self.admin, url(self.other, "settings"), dict(id=key, revision=1, count=1, sp="off")
            ).status_code,
            400,
        )
        self.assertEqual(len(list((self.t.folder / "activities" / key).iterdir())), 5)
        self.assertEqual(list(self.t.folder.iterdir()), [self.t.folder / "activities"])
