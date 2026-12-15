"""The portal accepts no game secrets and never forwards client device addresses."""

from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, TransactionTestCase, override_settings

from drapo.discovery import listing, snapshot
from drapo.quests import CATALOGUE, ROOT, read
from drapo.registration import recognize
from . import jobs
from .game import record
from .models import Tenant, Job
from .providers import local_devices
from .tests import fixtures, url, send, launch_data, synthetic_identity


class InventoryTests(TestCase):
    def setUp(self):
        fixtures(self)
        self.config = {
            "adb": [{"serial": "emulator-5554", "label": "Demo", "android_id": "0123456789abcdef"}]
        }
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        changed = override_settings(STATE=self.folder)
        changed.enable()
        self.addCleanup(changed.disable)
        self.path = self.folder / "devices.json"
        self.path.write_text(json.dumps(self.config))
        os.chmod(self.path, 0o600)

    def test_opaque_inventory_and_exclusive_reservation(self):
        lookup = "/api/admin/devices?provider=adb"
        self.assertEqual(self.client.get(lookup).status_code, 403)
        data = self.admin.get(lookup)
        self.assertNotIn(b"emulator-5554", data.content)
        self.assertNotIn(b"0123456789abcdef", data.content)
        token = data.json()["devices"][0]["id"]
        args = {"owner": self.u.pk, "revision": 1, "device": token, "provider": "adb"}
        self.assertEqual(send(self.client, url(self.t, "reserve"), args).status_code, 403)
        self.assertEqual(send(self.admin, url(self.other, "reserve"), args).status_code, 403)
        self.assertEqual(
            send(self.admin, url(self.t, "reserve"), dict(args, password="x")).status_code, 400
        )
        self.assertEqual(send(self.admin, url(self.t, "reserve"), args).status_code, 200)
        self.assertFalse(self.admin.get(lookup).json()["devices"])
        self.assertEqual(
            send(self.admin, url(self.other, "reserve"), dict(args, owner=self.owner.pk)).status_code,
            409,
        )
        detail = self.client.get(url(self.t)).json()
        self.assertTrue(detail["canLink"])
        self.assertFalse(detail["linked"])
        self.assertNotIn("deviceLabel", detail)
        self.assertNotIn("enrollee", detail)
        self.assertFalse(self.admin.get(url(self.t)).json()["canLink"])
        self.t.refresh_from_db()
        data = launch_data(self.t, "link", confirmed=True)
        self.assertEqual(send(self.admin, url(self.t, "launch"), data).status_code, 403)
        self.assertEqual(send(self.client, url(self.t, "launch"), dict(data, code="x")).status_code, 400)
        self.assertEqual(
            send(self.client, url(self.t, "launch"), dict(data, confirmed=False)).status_code, 400
        )
        self.assertFalse(Job.objects.exists())
        self.assertEqual(
            send(self.admin, url(self.t, "reserve"), dict(revision=2, release=True)).status_code, 200
        )
        self.assertEqual(len(self.admin.get(lookup).json()["devices"]), 1)

    def test_rejects_arbitrary_endpoints_and_unsafe_config(self):
        for serial in ["-s", "10.1.0.1:1234", "127.0.0.1:65536", "abc;echo", "with space"]:
            self.config["adb"][0]["serial"] = serial
            self.path.write_text(json.dumps(self.config))
            with self.assertRaises(ValueError):
                local_devices()
        self.config["adb"][0]["serial"] = "127.0.0.1:4321"
        self.path.write_text(json.dumps(self.config))
        self.assertEqual(len(local_devices()), 1)
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            local_devices()
        self.path.chmod(0o600)
        self.config["adb"] *= 2
        self.path.write_text(json.dumps(self.config))
        with self.assertRaises(ValueError):
            local_devices()

    def test_move_preserves_profile_and_rolls_back_an_unused_reservation(self):
        t = self.t
        t.label = "old"
        t.device = "old-phone"
        t.signature = synthetic_identity().raw
        t.save()
        token = local_devices()[0].token
        d = {"owner": self.u.pk, "revision": 1, "device": token, "provider": "adb", "replace": True}
        self.assertEqual(send(self.admin, url(t, "reserve"), d).status_code, 200)
        t.refresh_from_db()
        self.assertEqual(t.provider, "adb")
        self.assertTrue(t.reserved and t.can_release)
        self.assertFalse(self.client.get(url(t)).json()["linked"])
        self.assertEqual(
            send(self.client, url(t, "launch"), launch_data(t, "run", confirmed=True)).status_code, 409
        )
        self.assertEqual(t.profile["stp"]["value"], 20)
        from .imports import occupied

        self.assertEqual(occupied(), {t.device, "old-phone"})
        self.assertEqual(
            send(self.admin, url(t, "reserve"), dict(release=True, revision=2)).status_code, 200
        )
        t.refresh_from_db()
        self.assertEqual(t.device, "old-phone")
        self.assertEqual(t.provider, "clousd")
        self.assertFalse(t.reserved)
        self.assertEqual(occupied(), {"old-phone"})
        self.assertTrue(self.client.get(url(t)).json()["linked"])

    def test_no_inherited_events_or_w_modes(self):
        self.t.activities = {"rows": [{"title": "Only first"}], "keys": ["../../other"]}
        self.t.save()
        self.assertNotIn(b"Only first", self.admin.get(url(self.other)).content)
        for t in [self.t, self.other]:
            response = self.admin.get(url(t)).json()
            self.assertFalse(any(q["event"] for q in response["catalogue"]))
            w = next(s for s in response["strategies"] if s["id"] == "wcombo")
            self.assertFalse(w["enabled"])
            self.assertIn("W合体", w["reason"])

    def test_remap_saved_event_only_when_a_single_level_is_unchanged(self):
        from datetime import timedelta

        old = replace(CATALOGUE["ranma-easy"], key="scan-old", scanned=True)
        new = replace(old, key="scan-new", row=1)
        self.t.preferences = dict(id=old.key, sp="off", count=2)
        runner = SimpleNamespace(tenant=self.t, quests={old.key: old})
        for rows, key in [
            ([new], new.key),
            ([], old.key),
            ([new, replace(new, key="scan-extra")], old.key),
            ([replace(new, stp=old.stp + 1)], old.key),
            ([replace(new, jp="別のクエスト")], old.key),
            ([replace(new, difficulty="上級")], old.key),
            ([replace(new, until=new.until + timedelta(days=1))], old.key),
        ]:
            with self.subTest(rows=rows), patch.object(jobs, "available", return_value=rows):
                updated = jobs.checked_preferences(runner, self.t.profile, {"rows": []})
            self.assertEqual(updated, dict(id=key, sp="off", count=2))
            self.assertEqual(self.t.preferences["id"], old.key)

    def test_missing_preset_does_not_pick_another_activity_or_transfer_count(self):
        self.t.preferences = dict(id="scan-gone", count=3, sp="off")
        self.t.save()
        data = self.client.get(url(self.t)).json()
        self.assertEqual(data["prefs"], dict(id=None, count=1, sp="off"))
        self.t.refresh_from_db()
        self.assertEqual(self.t.preferences["id"], "scan-gone")

    def test_dates_with_shifted_banners_and_shop_exclusion(self):
        from datetime import datetime, timezone

        def row(name, y):
            return dict(x=145, y=y, w=250, h=23, text=name)

        now = datetime(2026, 12, 18, tzinfo=timezone.utc)
        date = "12/1112:00~1/323:59まで!"
        for y in [415, 795, 921]:
            rows = [row("銀河竹取物語", y - 64), row(date, y)]
            result = listing(rows, now)
            self.assertEqual(result[0]["until"], "2027-01-03T14:59:00+00:00")
            self.assertEqual(result[0]["title"], "銀河竹取物語")
            self.assertNotIn("y", snapshot(result)["rows"][0])
            self.assertFalse(listing(rows, datetime(2027, 1, 4, tzinfo=timezone.utc)))
            self.assertFalse(listing([row("交換所", y - 64), row(date, y)], now))


class HandoffTests(TransactionTestCase):
    def setUp(self):
        fixtures(self)
        self.t.device = "opaque-id"
        self.t.label = "Dedicated"
        self.t.enrollee = self.u
        self.t.character = "Sora"
        self.t.save()

    def tearDown(self):
        for runner, thread in list(jobs.registry.values()):
            runner.stop.set()
            runner.ready.set()
            thread.join(8)

    def wait(self, jid, finished=False):
        for _ in range(90):
            job = Job.objects.get(pk=jid)
            if (
                (not job.active and jid not in jobs.registry)
                if finished
                else job.detail["phase"] == "handoff"
            ):
                return job
            time.sleep(0.04)
        self.fail("Job did not settle")

    def exercise(self, duplicate):
        identity = synthetic_identity()
        if duplicate:
            self.other.signature = identity.raw
            self.other.save()

        def interactive(worker, *_):
            worker.update("pending", phase="handoff")
            if not worker.ready.wait(4):
                return "stopped", "timeout"
            worker.new_identity = identity
            worker.profile = record({}, {"stp": 66}, "device")
            worker.activities = snapshot([dict(title="A", status="special")])
            return "success", "bound"

        with patch.object(jobs.Runner, "live", interactive):
            data = launch_data(self.t, "link", confirmed=True)
            result = send(self.client, url(self.t, "launch"), data)
            self.assertEqual(result.status_code, 200)
            uid = Job.objects.get(tenant=self.t).pk
            self.wait(uid)
            args = dict(home=True, job=str(uid))
            self.assertEqual(send(self.admin, url(self.t, "ready"), args).status_code, 403)
            self.assertEqual(
                send(self.client, url(self.t, "ready"), dict(args, password="x")).status_code, 400
            )
            self.assertEqual(send(self.client, url(self.t, "ready"), args).status_code, 200)
            job = self.wait(uid, finished=True)
            self.assertNotEqual(send(self.client, url(self.t, "ready"), args).status_code, 200)
            self.t.refresh_from_db()
            if duplicate:
                self.assertEqual(job.result, "incomplete")
                self.assertFalse(self.t.signature)
                self.assertEqual(self.t.activities, {})
                self.assertEqual(self.t.profile["stp"]["value"], 20)
            else:
                self.assertEqual(job.result, "success")
                self.assertIsNone(self.t.enrollee)
                self.assertEqual(self.t.signature, identity.raw)
                self.assertEqual(self.t.profile["stp"]["value"], 66)
                self.assertEqual(self.t.revision, 2)
                self.assertEqual(self.t.activities["rows"][0]["title"], "A")
            self.assertFalse(self.other.activities)
            self.assertEqual(
                send(
                    self.admin, url(self.t, "reserve"), dict(release=True, revision=self.t.revision)
                ).status_code,
                409,
            )

    def test_own_handoff(self):
        self.exercise(False)

    def test_duplicate_handoff(self):
        self.exercise(True)

    def test_existing_role_moves_and_the_previous_phone_stays_reserved(self):
        self.t.signature = synthetic_identity().raw
        self.t.handover = {"previous": {"device": "another-old", "provider": "clousd"}}
        self.t.provider = "adb"
        self.t.save()
        self.exercise(False)
        self.assertFalse(self.t.reserved)
        self.assertEqual(self.t.handover, {"retired": ["another-old"]})
        from .imports import occupied

        self.assertEqual(occupied(), {"opaque-id", "another-old"})
