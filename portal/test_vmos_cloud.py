"""Offline VMOS production contracts, including the real web-to-worker queue."""
import base64
from datetime import timedelta
import json
import os
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

import cv2 as cv
import numpy as np
from django.db import transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from drapo.registration import Unrecognized
from scripts.vmos_android import connect, local_port
from . import dispatch, jobs
from .game import record
from .imports import occupied
from .models import Audit, Dispatch, Job, Tenant
from .providers import PROVIDERS
from .provision import SetupError
from .tests import fixtures, launch_data, send, synthetic_identity, url
from .views import compact
from .vmos import DayOffer, InventoryError, device_key
from .vmos_delivery import Delivery
from .vmos_panels import BOXES, fraction, grass_rewards, header_image, name_strip, patterns, seen
from .vmos_route import V08Identity, V08Route, V08Snapshot, readings
from .vmos_visit import VmosVisit
from .vmos_runtime import Client, Rental, VMOS, daily, expiry

DEVICES = "/api/admin/devices?provider=vmos"


def pad(code="authorized-child", **changes):
    start = int(time.time()) * 1000
    return dict(dict(userId=101, padCode=code, equipmentId="eq-" + code, createTime=start,
                     signExpirationTime=start+86400000, configId=4, configName="V08", androidVersion="13",
                     shareStatus="not_sharing", authorizeStatus="unauthorized", countryCode="HK",
                     isTrialEquipment=False, monthTransferSwitch=False, status=1), **changes)


class Offline(Client):
    def __init__(self):
        super().__init__("unused", "synthetic")
        self.child = pad()
        self.imports = {device_key(self.child)}
        self.backup = "backup-never-in-ui"
        self.master = pad("master", signExpirationTime=self.child["signExpirationTime"]+86400000*29)
        self.other = pad("other")
        self.rows = [self.master, self.child, self.other]
        self.created = pad("new")
        self.price = 100
        self.submissions = []
        self.lost_order = self.lost_restore = self.lost_ack = False
        self.recovery = 0
        self.stop = Mock(is_set=lambda: False, wait=lambda seconds: False)

    def _request(self, *args):
        raise AssertionError("unexpected provider call")

    def verify_backup(self, name=None, *, backup_id=None):
        return self.backup

    def day_offer(self):
        return DayOffer(13, self.price, 540, True)

    def quote(self, days):
        if days != 30:
            raise AssertionError("Unexpected lease")
        return DayOffer(14, 499, 540, True)

    def lookup(self, order):
        self.recovery += 1
        if self.lost_order:
            raise InventoryError()
        return dict(customOrderNo=order, orders=[dict(goodNum=1, payPrice=100, orderStatus=1)],
                    equipmentList=[{"equipmentId": self.created["equipmentId"], "padCode": self.created["padCode"]}])

    def post(self, name, **data):
        if name == "userPadList":
            return self.rows
        if name == "padDetails":
            return {"pageData": [dict(padCode=data["padCodes"][0], padStatus=10, online=1)]}
        if name == "createMoneyOrder":
            self.submissions.append((name, data))
            self.rows.append(self.created)
            if self.lost_ack or self.lost_order:
                raise InventoryError()
            return self.lookup(data["customOrderNo"])
        if name == "clonePadBackup":
            self.submissions.append((name, data))
            if self.lost_restore:
                raise InventoryError()
            return {"batchId": "original-batch"}
        if name == "queryBackupBatch" and data == {"batchId": "original-batch"}:
            return dict(taskStatus=2, successCount=1,
                        items=[dict(status=2, padCode=self.created["padCode"], backupId=self.backup)])
        raise AssertionError(name)


class Contracts(TestCase):
    def test_credentials_worker_only(self):
        config = json.dumps(dict(access="account", secret="secret", backup="backup", imports=[]))
        with patch.dict(os.environ, DRAPO_COMPONENT="web", DRAPO_TESTING="", VMOS_CREDENTIALS=config):
            with self.assertRaises(InventoryError):
                Client.worker()
            from .cloud import main
            with self.assertRaisesRegex(RuntimeError, "Mixed credential scopes"):
                main()
        with patch.dict(os.environ, DRAPO_COMPONENT="worker", VMOS_CREDENTIALS=config):
            self.assertEqual(Client.worker().backup, "backup")
        self.assertIs(PROVIDERS["vmos"], VMOS)

    def test_only_pinned_unshared_daily_on_same_lease(self):
        c = Offline()
        row, = c.catalogue()["devices"]
        self.assertEqual(row["key"], device_key(c.child))
        for key, value in dict(isTrialEquipment=True, shareStatus="shared", authorizeStatus="authorized",
                               configId=3, configName="T04", countryCode="JP", monthTransferSwitch=True,
                               androidVersion="14", signExpirationTime=1).items():
            self.assertFalse(daily(dict(c.child, **{key: value})))
        for k in ("userId", "padCode", "equipmentId", "createTime", "signExpirationTime"):
            self.assertNotEqual(device_key(c.child), device_key(dict(c.child, **{k: "changed"})))
        c.price = 101
        self.assertIsNone(c.catalogue()["offer"])
        self.assertEqual(len(c.catalogue()["devices"]), 1)
        c.rows.append(dict(c.child, padCode="conflict"))
        with self.assertRaises(InventoryError):
            c.catalogue()

    def test_name_reads_two_strips_or_requires_admin_confirmation(self):
        tag = synthetic_identity()
        image = np.zeros((1200, 540, 3), np.uint8)
        image[43:63, 18:126] = cv.cvtColor(tag.label, cv.COLOR_GRAY2BGR)
        first = SimpleNamespace(image=image)
        second = SimpleNamespace(image=image.copy())
        visit = Mock(character="Rowan")
        with patch("portal.vmos_visit.read_rows", side_effect=[["Rowan"], ["Rowan"]]) as ocr:
            VmosVisit.check_first_name(visit, tag, first, second)
        self.assertEqual(ocr.call_count, 2)
        for args, frame in zip(ocr.call_args_list, (first, second)):
            crop, = args.args[0]
            self.assertEqual(crop.shape, (20, 108, 3))
            self.assertTrue(np.shares_memory(crop, frame.image))
        visit.confirm_tag.assert_not_called()
        for replies in ([["Rowan"], ["Other"]], [Unrecognized("timeout")], [["Rowan"], Unrecognized("timeout")]):
            visit.reset_mock()
            with patch("portal.vmos_visit.read_rows", side_effect=replies):
                VmosVisit.check_first_name(visit, tag, first, second)
            visit.confirm_tag.assert_called_once_with(tag)

    def test_header_excludes_banners_and_independent_stp_survives_ocr_failure(self):
        im = np.full((1200, 540, 3), 119, np.uint8)
        im[43:63, 18:126] = 203
        hud = header_image(im)
        self.assertTrue(np.array_equal(hud[35:55, 18:126], name_strip(im)))
        self.assertTrue((hud[422:454, 311:395] == 119).all())
        self.assertTrue((hud[765:807, 460:523] == 119).all())
        self.assertFalse(hud[190:410].any())
        self.assertFalse(hud[832:].any())
        self.assertTrue((im[832:] == 119).all())
        im[789:802, 499:517] = 241
        im[808:821, 510:514] = 225
        aligned = header_image(im)
        self.assertTrue((aligned[774:787, 499:517] == 241).all())
        self.assertTrue((aligned[793:806, 510:514] == 225).all())
        with patch("portal.vmos_route.header", side_effect=Unrecognized("timeout")), \
                patch("portal.vmos_route.fraction", side_effect=[(50, 100), None]):
            self.assertEqual(readings(im), {"stp": 50, "capacity": 100})
            self.assertEqual(readings(im), {})

    def test_verified_home_snapshot_reads_each_value_once_and_keeps_missing_fields(self):
        image = np.zeros((1200, 540, 3), np.uint8)
        snap = V08Snapshot(Mock(), verified=True)
        snap("dungeon", image)
        prior = record({}, {"level": 302, "stones": 12}, "device", "2020-01-01")
        with patch("portal.vmos_route.seen", side_effect=AssertionError("no lobby template")), \
                patch("portal.vmos_route.header", side_effect=Unrecognized("timeout")), \
                patch("portal.vmos_route.read_stats", return_value={"stones": 0}), \
                patch("portal.vmos_route.fraction", return_value=(855, 855)) as stp:
            profile = snap.merge(prior)
        stp.assert_called_once()
        self.assertEqual(profile["level"], prior["level"])
        self.assertEqual(profile["stones"]["value"], 0)
        self.assertEqual(profile["stp"]["value"], 855)
        self.assertNotIn("bag", profile)

    def test_stp_left_gauge_requires_three_consistent_reads_and_stable_pixels(self):
        im = np.zeros((1200, 540, 3), np.uint8)
        # Synthetic strokes at the left edge of the 4.14.0 STP gauge.
        for x in (190, 201, 212, 226, 242, 253, 264):
            im[83:96, x:x+4] = (180, 176, 250)
        first = SimpleNamespace(image=im)
        changed = im.copy()
        changed[86:91, 201:205] = 15
        self.assertTrue(V08Route.balance_stable(None, first, first))
        self.assertFalse(V08Route.balance_stable(None, first, SimpleNamespace(image=changed)))
        self.assertFalse(V08Route.balance_stable(None, first, SimpleNamespace(image=np.roll(im, 105, axis=1))))
        with patch("portal.vmos_panels.recognize") as legacy, patch("portal.vmos_panels.subprocess.run") as ocr:
            ocr.return_value.stdout = b"106/320"
            self.assertEqual(fraction(im), (106, 320))
            self.assertEqual(ocr.call_count, 3)
            ocr.side_effect = [SimpleNamespace(stdout=s) for s in (b"106/320", b"105/320", b"106/320")]
            self.assertIsNone(fraction(im))
            legacy.assert_not_called()
            legacy.return_value = (8, 120)
            self.assertEqual(fraction(np.roll(im, 105, axis=1)), (8, 120))

    def test_grass_rewards_reject_incomplete_or_ambiguous_readings(self):
        im = np.zeros((1200, 540, 3), np.uint8)
        self.assertFalse(grass_rewards(im))
        samples = [100, 100, 109, 109, 580, 580, 805, 805]
        with patch("portal.vmos_panels.seen", return_value=True), patch("portal.vmos_panels._reward_digits") as read:
            read.side_effect = samples
            self.assertTrue(grass_rewards(im))
            for values in (samples[:-1]+[None], samples[:-1]+[804], samples[:-2]+[580, 580],
                           [100, 100, 108, 108]+samples[4:]):
                read.side_effect = values
                self.assertFalse(grass_rewards(im))

    def test_departure_only_from_the_verified_grassland_panel(self):
        from drapo.device import Frame, PACKAGE
        from drapo.jev import Box, Decision
        from drapo.quests import CATALOGUE
        from drapo.semantic import Journey
        from .test_cloud import label

        frame = Frame(np.zeros((1200, 540, 3), np.uint8), PACKAGE, 1080, 2400, 1)
        route = V08Route(Mock(), Mock(raw=b"role"), CATALOGUE["grass"])
        route.identity.owns.return_value = True
        runs = Journey(1, steps=route.steps)
        runs.commit(("stage", {}))
        self.assertTrue(runs.permit)
        self.assertIsNone(route.match(frame))
        decision = Decision("depart", .99, .99, Box(.71, .53, .80, .56, .99))
        rows = [label("冒険をはじマローン!", 153, 150), label("キャンセル", 82, 646),
                label("デッキ", 222, 646), label("OK", 384, 646, 48)]
        with patch("portal.jev_menu.read_menu", return_value=decision) as jev, \
                patch("portal.vmos_play_menu.recognize", return_value=rows):
            route.probe(frame, runs, False, lambda: None, lambda: False)
            self.assertEqual(set(jev.call_args.kwargs["options"]), {"depart"})
            self.assertEqual(route.match(frame), ("depart", dict(op="tap", x=816, y=1308)))
            route.identity.owns.return_value = False
            self.assertIsNone(route.match(frame))
            route.identity.owns.return_value = True
            rows.pop(0)
            route.probe(frame, runs, False, lambda: None, lambda: False)
            self.assertIsNone(route.match(frame))

    def test_menu_load_waits_without_repeating_a_tap(self):
        self.enterContext(patch("portal.menu_session.recognize", return_value=[]))
        from drapo.device import Frame, PACKAGE
        from drapo.jev import Box, Decision

        phone, route, stop = Mock(), Mock(), Mock()
        stop.is_set.return_value = False
        phone.cmd.return_value = b"mInputShown=false"
        frames = [Frame(np.zeros((1200, 540, 3), np.uint8), PACKAGE, 1080, 2400, seq)
                  for seq in (4, 5, 7, 8, 9)]
        for frame in frames:
            frame.image[805:1020:5] = 90
        phone.observe.side_effect = frames
        self.clock = 1.
        self.enterContext(patch("portal.vmos_route.time", monotonic=lambda: self.clock))
        stop.wait.side_effect = lambda delay: setattr(self, "clock", self.clock + delay)
        phone.act.return_value = {"seq": 6}
        go = Decision("dungeon", .99, .99, Box(.15, .75, .25, .85, .99))
        wait = Decision("wait", .99, 0, None)
        ready = Decision("stage", .99, .99, None)
        with patch("portal.jev_menu.read_menu", side_effect=[go, wait, go, ready]):
            V08Route.prepare(route, phone, Mock(), stop)
        phone.act.assert_called_once_with(dict(op="tap", x=216, y=1920), frame=frames[1], before_input=ANY)
        phone.observe.side_effect = frames
        phone.act.reset_mock()
        route.identity.owns.side_effect = [True, True, False]
        with patch("portal.jev_menu.read_menu", return_value=go) as read, self.assertRaises(Unrecognized):
            V08Route.prepare(route, phone, Mock(), stop)
        self.assertEqual(phone.act.call_count, 1)
        read.assert_called_once()

    def test_failed_connection_still_closes_both_adb_endpoints(self):
        client = Mock(pad="only-this-child")
        client.stop.wait.return_value = False
        client.post.side_effect = [None, InventoryError(), None, None]
        with self.assertRaises(InventoryError), connect(client, Mock(), production=True):
            self.fail("failed ADB must not yield a device")
        self.assertEqual(client.post.call_args_list, [
            call("openOnlineAdb", padCodes=[client.pad], openStatus=1),
            call("adb", padCode=client.pad, enable=True, expireMinutes=360),
            call("adb", padCode=client.pad, enable=False),
            call("openOnlineAdb", padCodes=[client.pad], openStatus=0),
        ])

    def test_independent_loopbacks_and_no_blank_cue(self):
        with local_port() as a, local_port() as b, local_port() as c, local_port() as d:
            self.assertEqual(len({a, b, c, d}), 4)
        with local_port() as again:
            self.assertIn(again, (a, b, c, d))
        self.assertEqual(set(patterns()), set(BOXES) | {"download"})
        image = np.zeros((1200, 540, 3), np.uint8)
        self.assertFalse(any(seen(image, kind) for kind in patterns()))
        with self.assertRaises(Unrecognized):
            V08Identity.capture(image)
        expected = synthetic_identity()
        image[43:63, 18:126] = cv.cvtColor(expected.label, cv.COLOR_GRAY2BGR)
        self.assertTrue(V08Identity(expected.raw).owns(image))
        self.assertFalse(V08Identity(expected.raw).owns(np.roll(image, 9, axis=0)))


class PersonalVmosBindingTests(SimpleTestCase):
    def setUp(self):
        lease = dict(restored=True, transfer_sent=True, transfer_confirmed=True)
        pool = dict(automatic=True, saved=True, owner=1, bound=False)
        tenant = Tenant(owner_id=1, provider="vmos", alias="test2", character="", signature=None,
                        handover={"pool": pool, "vmos": lease})
        runner = SimpleNamespace(tenant=tenant, stop=Event(), update=Mock(),
                                 vmos_transfer=True, vmos_download=True)
        visit = self.visit = VmosVisit(None, runner.update, enrol=Event(), character=tenant.character)
        visit.runner = runner
        visit.rental = Rental(tenant, runner, Offline())
        visit.rental.update = Mock()
        visit.args = SimpleNamespace(vmos_until=time.monotonic() + 120)
        visit.pause = Mock()
        visit.manual = Mock()
        visit.confirm_tag = Mock()
        self.transfer = self.enterContext(patch("portal.vmos_visit.Transfer"))
        self.ocr = self.enterContext(patch("portal.vmos_visit.read_rows"))
        self.enterContext(patch("portal.vmos_visit.seen", side_effect=lambda im, key: key == "home"))

        image = np.zeros((1200, 540, 3), np.uint8)
        name_strip(image)[:] = cv.cvtColor(synthetic_identity().label, cv.COLOR_GRAY2BGR)
        # Resume check, advance, then two independent pairs of home observations.
        self.frames = [SimpleNamespace(image=image.copy()) for _ in range(6)]
        visit.capture = Mock(side_effect=self.frames)

    def tearDown(self):
        self.ocr.assert_not_called()
        self.visit.manual.assert_not_called()
        self.visit.confirm_tag.assert_not_called()

    def test_first_transfer_reads_updated_lease_and_binds_without_name_input(self):
        tenant = self.visit.rental.t
        tenant.handover["vmos"] = {"restored": True}

        def confirmed():
            # Rental.update replaces the entire handover after the game acknowledges the transfer.
            tenant.handover = dict(tenant.handover, vmos=dict(restored=True, transfer_sent=True,
                                                             transfer_confirmed=True))

        self.transfer.return_value.run.side_effect = confirmed
        self.visit.bind()
        self.transfer.assert_called_once_with(self.visit)
        self.transfer.return_value.run.assert_called_once()
        self.assertEqual(self.visit.identity.raw, synthetic_identity().raw)
        self.assertTrue(self.visit.rental.update.call_args.kwargs["verified"])

    def test_another_owner_cannot_bind_the_visible_tag(self):
        self.visit.rental.t.owner_id = 2
        self.assert_bind_rejected()

    def test_resume_confirmed_transfer_binds_visible_tag_without_using_alias(self):
        self.visit.bind()
        self.transfer.assert_not_called()
        self.assertIsInstance(self.visit.identity, V08Identity)
        self.assertEqual(self.visit.identity.raw, synthetic_identity().raw)
        self.assertIs(self.visit.images[0], self.frames[-1].image)
        self.assertTrue(self.visit.rental.update.call_args.kwargs["verified"])

    def assert_bind_rejected(self):
        with self.assertRaises(Unrecognized):
            self.visit.bind()
        self.transfer.assert_not_called()
        self.assertFalse(self.visit.images)
        self.assertFalse(any(c.kwargs.get("verified") for c in self.visit.rental.update.call_args_list))

    def test_submitted_transfer_without_confirmation_cannot_bind(self):
        del self.visit.rental.lease["transfer_confirmed"]
        self.assert_bind_rejected()
        self.assertIsNone(self.visit.identity)

    def test_first_home_pair_rejects_a_changed_tag(self):
        self.frames[3].image = np.roll(self.frames[3].image, 9, axis=0)
        self.assert_bind_rejected()

    def test_last_home_pair_must_still_match_the_first_tag(self):
        for frame in self.frames[-2:]:
            frame.image = np.roll(frame.image, 9, axis=1)
        self.assert_bind_rejected()


@override_settings(CLOUD=True, LOCAL=False)
class ConsoleTests(TestCase):
    def setUp(self):
        fixtures(self)
        self.cloud = Offline()
        self.inventory = self.enterContext(patch("portal.dispatch.vmos_catalogue", side_effect=self.cloud.catalogue))
        self.invoke = self.enterContext(patch("portal.dispatch.invoke"))

    def reserve(self, existing=False, tenant=None, **kw):
        t = tenant or self.t
        option = self.admin.get(DEVICES).json()["devices"][0]["id"] if existing else "new"
        body = dict(revision=t.revision, owner=self.owner.pk, provider="vmos", device=option)
        response = send(self.admin, url(t, "reserve"), {**body, **kw})
        t.refresh_from_db()
        return response

    def start(self, **opts):
        data = launch_data(self.t, "link", confirmed=True, rentVmos=self.t.vmos_setup == "new", **opts)
        response = send(self.admin, url(self.t, "launch"), data)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(send(self.admin, url(self.t, "launch"), data).json()["job"], response.json()["job"])
        with transaction.atomic():
            job, = dispatch._claim("offline", 4)
        self.t.refresh_from_db()
        runner = SimpleNamespace(stop=self.cloud.stop, action="link", job_id=job.pk, update=Mock(),
                                 tenant=self.t, new_identity=synthetic_identity(), activities=None, quests={})
        return job, Rental(self.t, runner, self.cloud)

    def test_admin_only_opaque_inventory(self):
        self.assertEqual(self.client.get(DEVICES).status_code, 403)
        self.inventory.assert_not_called()
        response = self.admin.get(DEVICES)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["devices"]), 1)
        self.assertEqual(response.json()["offer"]["price"], 100)
        for text in (self.cloud.backup, "master", "template", "equipmentId",
                     self.cloud.child["padCode"], device_key(self.cloud.child)):
            self.assertNotIn(text, str(response.json()))
        self.assertEqual(self.reserve(owner=self.u.pk).status_code, 403)
        self.assertEqual(self.reserve(device=device_key(self.cloud.other)).status_code, 409)
        self.assertFalse(self.t.reserved)

    def test_switch_preserves_stopped_clousd_and_reservation_does_not_charge(self):
        self.t.device, self.t.label = "old", "old-clousd"
        self.t.handover = {"cloud_key": "original", "started": True, "submitted": True}
        self.t.save()
        self.assertTrue(compact(self.t, self.owner)["canSwitchVmos"])
        self.assertEqual(self.reserve().status_code, 409)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="link")
        self.assertEqual(self.reserve(switchVmos=True).status_code, 409)
        job.active = False
        job.save()
        self.t.phone_state = {"state": "unknown"}
        self.t.save()
        self.assertEqual(self.reserve(switchVmos=True).status_code, 409)
        self.t.phone_state = {"state": "stopped"}
        self.t.save()
        self.assertEqual(self.reserve(switchVmos=True).status_code, 200)
        self.assertEqual(self.t.vmos_setup, "new")
        self.assertIn("old", occupied())
        self.assertFalse(self.t.cloud_setup)
        self.assertNotIn("cloud_key", self.t.handover)
        self.assertFalse(self.cloud.submissions)
        self.invoke.assert_not_called()
        self.assertEqual(send(self.admin, url(self.t, "reserve"),
                              dict(release=True, revision=self.t.revision)).status_code, 200)
        self.assertIn("old", occupied())

    def test_existing_never_orders_clones_or_transfers(self):
        self.assertEqual(self.reserve(True).status_code, 200)
        self.assertEqual(self.t.vmos_setup, "existing")
        self.assertFalse(self.admin.get(DEVICES).json()["devices"])
        for extra in ({"rentVmos": True}, {"vmosTransfer": True}, {"vmosDownload": True}, {"createCloud": True}):
            data = launch_data(self.t, "link", confirmed=True, **extra)
            self.assertEqual(send(self.admin, url(self.t, "launch"), data).status_code, 400)
        job, rental = self.start()
        rental.prepare()
        self.assertFalse(self.cloud.submissions)
        self.assertEqual(self.cloud.pad, self.cloud.child["padCode"])
        self.assertEqual(self.admin.get(url(self.t, "transfer")).status_code, 409)
        self.assertEqual(send(self.admin, url(self.t, "open-store"), {"job": str(job.pk)}).status_code, 409)
        original = dict(self.t.handover["vmos"])
        jobs.persist(job, rental.runner, "end", {"result": "success"}, {"state": "leased"}, self.t.profile)
        self.t.refresh_from_db()
        self.assertFalse(self.t.reserved)
        self.assertEqual(self.t.handover["vmos"], original)
        self.assertTrue(self.t.signature)
        self.assertNotIn(self.t.device, str(self.client.get(url(self.t)).json()))

    def test_vmos_home_card_counts_survive_sync_and_console_refresh(self):
        from .test_vmos_hud import home
        self.assertEqual(self.reserve(True).status_code, 200)
        job, rental = self.start()
        rental.prepare()
        visit = VmosVisit(rental.runner.new_identity, Mock())
        visit.images, visit.deck, visit.sp = [home("8", "68/85", "0")], [], None
        with patch("portal.game.recognize", side_effect=Unrecognized("timeout")), \
                patch("portal.vmos_route.fraction", return_value=(50, 100)):
            readings = visit.read()
        at = timezone.now().isoformat()
        profile = record(self.t.profile, readings, "device", at)
        jobs.persist(job, rental.runner, "end", {"result": "success"}, {"state": "leased"}, profile)
        detail = self.client.get(url(self.t)).json()
        refreshed = self.client.get("/api/console", {"game": str(self.t.pk)}).json()["detail"]
        for data in (detail, refreshed):
            self.assertEqual((data["level"], data["stones"]), (8, 0))
            self.assertEqual(data["profile"]["bag"], dict(value=68, source="device", at=at))
            self.assertEqual(data["profile"]["bagLimit"], dict(value=85, source="device", at=at))
            self.assertEqual(data["capacity"], 100)
        self.assertFalse(self.cloud.submissions)

    def test_worker_only_sets_geometry_once_on_an_acknowledged_restore(self):
        self.assertEqual(self.reserve().status_code, 200)
        _, rental = self.start()
        runner = rental.runner
        runner.set_device = Mock()
        worker = VMOS(self.t, runner)
        args = SimpleNamespace(inspect_account=Mock())
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="worker",
                                    VMOS_CREDENTIALS=json.dumps({"backup": self.cloud.backup})))
        with patch.object(Client, "worker", return_value=self.cloud), \
                patch("scripts.vmos_android.connect") as tunnel, patch.object(worker, "session", return_value=0):
            self.assertEqual(worker.run(args, runner.stop), 0)
            self.assertEqual(worker.run(args, runner.stop), 0)
        self.assertEqual(tunnel.call_args_list, [
            call(self.cloud, runner.update, preserve_geometry=False, production=True),
            call(self.cloud, runner.update, preserve_geometry=True, production=True),
        ])
        self.assertEqual([name for name, data in self.cloud.submissions], ["createMoneyOrder", "clonePadBackup"])
        self.assertEqual(runner.set_device.call_args, call("leased"))

    def test_launch_requires_admin_and_separate_rental_consent(self):
        self.assertEqual(self.reserve().status_code, 200)
        for opts in ({}, {"rentVmos": 1}, {"rentVmos": True, "createCloud": True}, {"vmosTransfer": "yes"}):
            data = launch_data(self.t, "link", confirmed=True, **opts)
            self.assertEqual(send(self.admin, url(self.t, "launch"), data).status_code, 400)
        data = launch_data(self.t, "link", confirmed=True, rentVmos=True)
        self.assertEqual(send(self.client, url(self.t, "launch"), data).status_code, 403)
        self.assertEqual(send(self.admin, url(self.t, "launch"), data).status_code, 200)
        Job.objects.update(options={"revision": self.t.revision, "rentVmos": False})
        with transaction.atomic():
            self.assertFalse(dispatch._claim("denied", 4))
        self.assertFalse(self.cloud.submissions)

    def test_recover_lost_reply_and_preserve_lease(self):
        self.reserve()
        self.cloud.lost_ack = True
        job, rental = self.start(vmosTransfer=True, vmosDownload=True)
        rental.prepare()
        self.assertEqual(self.t.vmos_setup, "assigned")
        self.assertEqual(self.t.device, device_key(self.cloud.created))
        self.assertFalse(self.t.can_release)
        self.assertEqual(self.cloud.recovery, 1)
        rental.prepare()
        order, clone = self.cloud.submissions
        self.assertFalse(order[1]["autoRenew"])
        self.assertEqual(order[1]["goodNum"], 1)
        self.assertEqual(clone[1]["pads"], [{"padCode": self.cloud.created["padCode"]}])
        rental.update(transfer_sent=True)
        rental.update(download_sent=True)
        for name in ("transfer_sent", "download_sent"):
            with self.assertRaises(SetupError):
                rental.update(**{name: True})
        jobs.persist(job, rental.runner, "end", {"result": "success"}, {"state": "leased"}, self.t.profile)
        self.t.refresh_from_db()
        self.assertTrue(self.t.signature)
        self.assertFalse(self.t.vmos_setup)
        self.assertEqual(self.t.handover["vmos"]["assigned"], self.t.device)
        self.assertNotIn("prior", self.t.handover["vmos"])

    def test_lost_order_never_reposted_after_restart(self):
        self.reserve()
        self.cloud.lost_order = True
        job, rental = self.start()
        with self.assertRaises(SetupError):
            rental.prepare()
        job.active = False
        job.save()
        self.t.refresh_from_db()
        self.assertEqual(self.t.vmos_setup, "locate")
        self.cloud.lost_order = False
        _, resumed = self.start()
        resumed.prepare()
        self.assertEqual([k for k, _ in self.cloud.submissions], ["createMoneyOrder", "clonePadBackup"])

    def test_missing_restore_ack_blocks_overwrite(self):
        self.reserve()
        self.cloud.lost_restore = True
        _, rental = self.start()
        with self.assertRaises(InventoryError):
            rental.prepare()
        self.t.refresh_from_db()
        self.assertEqual(self.t.vmos_setup, "uncertain")
        with self.assertRaises(SetupError):
            rental.prepare()
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_wrong_equipment_and_revocation_fail_closed(self):
        self.reserve()
        job, rental = self.start()
        self.cloud.created["equipmentId"] = self.cloud.master["equipmentId"]
        with self.assertRaises(InventoryError):
            rental.prepare()
        self.assertEqual(len(self.cloud.submissions), 1)
        Job.objects.filter(pk=job.pk).update(stop="stop")
        with self.assertRaises(SetupError):
            rental.prepare()
        self.assertEqual(len(self.cloud.submissions), 1)

    def test_offer_or_binding_changes_block_without_fallback(self):
        self.reserve()
        _, rental = self.start()
        self.cloud.backup = "changed"
        with self.assertRaises(SetupError):
            rental.prepare()
        self.assertEqual(self.cloud.submissions, [])

    def test_lease_timeout_and_refused_template(self):
        self.reserve(True)
        lease = self.t.handover["vmos"]
        lease["expires"] = (timezone.now() - timedelta(seconds=1)).isoformat()
        self.t.save()
        result = send(self.admin, url(self.t, "launch"), launch_data(self.t, "link", confirmed=True))
        self.assertEqual(result.status_code, 409)
        self.invoke.assert_not_called()

    def test_owner_only_challenge_real_oaep_and_cleanup(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        self.reserve()
        job, rental = self.start(vmosTransfer=True)
        rental.prepare()
        delivery = Delivery(self.t, job.pk, job.execution)

        def ready():
            Job.objects.filter(pk=job.pk).update(detail={"phase": "transfer", "transferStep": "input"})

        def respond(_):
            self.assertEqual(self.client.get(url(self.t, "transfer")).status_code, 403)
            self.assertNotEqual(self.admin.get(url(self.other, "transfer")).status_code, 200)
            data = self.admin.get(url(self.t, "transfer")).json()
            key = serialization.load_der_public_key(base64.b64decode(data["publicKey"]))
            token = data["token"]
            cipher = key.encrypt(b'["example-key","test-pass"]', padding.OAEP(
                mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(),
                label=f"drapo-transfer-v1/{job.pk}/{token}".encode()))
            body = dict(job=str(job.pk), token=token, confirmed=True, cipher=base64.b64encode(cipher).decode())
            endpoint = url(self.t, "transfer/submit")
            self.assertEqual(send(self.admin, endpoint, {**body, "password": "denied"}).status_code, 400)
            self.assertEqual(send(self.admin, endpoint, body).status_code, 200)
            self.assertEqual(send(self.admin, endpoint, body).status_code, 409)
            self.assertNotIn(token, str(self.admin.get(url(self.t, "progress")).json()))

        with override_settings(COMPONENT="worker"):
            values = delivery.receive(time.monotonic()+120, respond, ready)
        self.assertEqual(values, ["example-key", "test-pass"])
        job.refresh_from_db()
        self.assertNotIn("transfer", job.options)
        self.assertNotIn("test-pass", str(Audit.objects.all().values_list("note", flat=True)))

    def test_first_tag_transcription_requires_exact_role_and_live_admin(self):
        self.reserve(True)
        job, rental = self.start()
        job.detail = {"phase": "role"}
        job.options["roleCheck"] = dict(token="test", expires=time.time()+60, device=self.t.device,
                                        revision=self.t.revision, tag="placeholder")
        job.save()
        self.assertEqual(self.client.get(url(self.t, "role")).status_code, 403)
        self.assertEqual(self.admin.get(url(self.t, "role")).status_code, 200)
        endpoint = url(self.t, "role/confirm")
        body = dict(token="test", job=str(job.pk), character="wrong")
        self.assertEqual(send(self.admin, endpoint, body).status_code, 400)
        body.update(character=self.t.character)
        self.assertEqual(send(self.admin, endpoint, body).status_code, 200)
        self.assertEqual(send(self.admin, endpoint, body).status_code, 409)
        with transaction.atomic():
            dispatch._interrupted(dispatch.lock())
        job.refresh_from_db()
        self.assertEqual(job.options, {})


@override_settings(CLOUD=True, LOCAL=False)
class VMOSWorkerTests(TransactionTestCase):
    def test_real_dispatch_inventory_and_refresh_avoid_clousd(self):
        fixtures(self)
        cloud = Offline()
        self.t.device = device_key(cloud.child)
        self.t.label = "VMOS"
        self.t.signature = synthetic_identity().raw
        self.t.provider = "vmos"
        self.t.handover = {"vmos": {"imported": True, "expires": expiry(cloud.child)}}
        self.t.save()
        with patch("portal.dispatch.invoke"), patch("portal.providers.Clousd") as clousd, \
                patch("portal.vmos_runtime.Client.worker", return_value=cloud):
            response = send(self.admin, url(self.t, "launch"), launch_data(self.t, "refresh"))
            self.assertEqual(response.status_code, 200)
            Dispatch.objects.update(vmos_pending=True, inventory=[{"name": "unchanged"}])
            with override_settings(TESTING=False):
                dispatch.serve("offline-check", Event(), pause=.05)
            row = Dispatch.objects.get()
            self.assertEqual(row.inventory, [{"name": "unchanged"}])
            self.assertFalse(row.vmos_pending)
            self.assertEqual(row.vmos_inventory["offer"]["price"], 100)
            self.assertEqual(Job.objects.get().result, "success")
            self.assertEqual(dispatch.vmos_catalogue(), row.vmos_inventory)
            clousd.assert_not_called()
            self.assertFalse(cloud.submissions)
