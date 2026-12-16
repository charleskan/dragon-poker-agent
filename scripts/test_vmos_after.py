"""Offline V08 continuation tests. Never connect to the provider or a handset."""
from datetime import datetime
from fractions import Fraction
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock, patch

import av
import cv2 as cv
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.registration import Unrecognized
from portal.transfer_screen import Page
from portal.vmos import InventoryError
from scripts import vmos_after as after
from scripts import vmos_handoff as handoff
from scripts import vmos_trial as trial
from scripts.vmos_android import V08
from scripts.vmos_resume import check_records
from scripts.vmos_profile import V08Identity, full_gauge, GLYPHS


class HandoffTests(TestCase):
    def setUp(self):
        self.paid_at = "2026-01-01 18:20:03"
        epoch = datetime.strptime(self.paid_at, handoff.FORMAT).replace(tzinfo=handoff.ZONE).timestamp()
        self.now = patch("scripts.vmos_trial.time.time", return_value=epoch + 30)
        self.now.start()
        self.addCleanup(self.now.stop)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.client = handoff.Handoff("test", "offline")
        self.child = dict(padCode="day", equipmentId=3, userId=7, configName="V08", configId=4,
                          androidVersion="13", countryCode="HK", status=1,
                          isTrialEquipment=False, shareStatus="not_sharing", monthTransferSwitch=False,
                          createTime=int(epoch*1000), signExpirationTime=int((epoch+86400)*1000))
        self.phones = [dict(self.child, padCode="month", equipmentId=2,
                            signExpirationTime=int((epoch+30*86400)*1000)), self.child]
        self.bill = dict(type=2, status=1, amount=-100, completeTime=self.paid_at, orderId="test-order")
        self.client._request = Mock(side_effect=self.request)

    def request(self, name, method, body):
        self.assertEqual(method, "POST")
        if name == "userPadList":
            return self.phones
        if name == "padDetails":
            self.assertEqual(json.loads(body)["padCodes"], ["day"])
            return {"pageData": [dict(padCode="day", padStatus=10, online=1)]}
        if name == "selectPaidOrderList":
            filters = json.loads(body)
            self.assertEqual(filters["completeStartTime"], filters["completeEndTime"])
            return dict(total=1, records=[self.bill])
        self.fail("Unexpected provider operation")

    def pin(self):
        p = self.folder / handoff.RECEIPT
        p.write_text(json.dumps(self.client.reconcile(self.paid_at)))
        p.chmod(0o600)
        self.assertNotIn("test-order", p.read_text())
        self.assertNotIn("equipmentId", p.read_text())

    def test_new_mac_can_only_resume_after_transfer(self):
        self.pin()
        with patch.object(handoff, "STATE", self.folder):
            self.assertEqual(self.client.resolve(after_transfer=True).pad, "day")
            for op in (self.client.resolve, lambda: self.client.provision(Mock()),
                       lambda: self.client.post("createMoneyOrder"), lambda: self.client.post("clonePadBackup")):
                with self.assertRaises(InventoryError):
                    op()
            (self.folder / "grass.lock").touch()
            with self.assertRaises(InventoryError):
                self.client.resolve(after_transfer=True)

    def test_original_records_do_not_mix_with_cross_mac_receipt(self):
        self.pin()
        for name in handoff.ORIGINAL:
            p = self.folder / name
            p.touch()
            with self.assertRaises(InventoryError):
                handoff.receipt(self.folder)
            p.unlink()

    def test_pin_rejects_reassignment_or_different_payment(self):
        self.pin()
        with patch.object(handoff, "STATE", self.folder):
            for field, value in (("equipmentId", 5), ("userId", 20), ("padCode", "replacement"),
                                 ("shareStatus", "shared"), ("monthTransferSwitch", True),
                                 ("configName", "T04"), ("countryCode", "JP"), ("status", 2),
                                 ("isTrialEquipment", True), ("signExpirationTime", 0)):
                with self.subTest(field=field), patch.dict(self.child, {field: value}):
                    with self.assertRaises(InventoryError):
                        self.client.resolve(after_transfer=True)
            for field, value in (("orderId", "another"), ("type", 1), ("status", 0), ("amount", -200)):
                with self.subTest(field=field), patch.dict(self.bill, {field: value}):
                    with self.assertRaises(InventoryError):
                        self.client.resolve(after_transfer=True)

    def test_ambiguous_target_and_lease_expiry(self):
        self.phones.append(dict(self.child, padCode="second", equipmentId=8))
        with self.assertRaises(InventoryError):
            self.client.reconcile(self.paid_at)
        self.phones.pop()
        with patch("scripts.vmos_trial.time.time", return_value=self.child["signExpirationTime"]/1000):
            with self.assertRaises(InventoryError):
                self.client.reconcile(self.paid_at)

    def test_original_records_require_explicit_mode_and_same_order(self):
        for name, value in (("order.ref", "id"), ("order.lock", "id"), ("clone.batch", "b"), ("v08pad", "base")):
            (self.folder/name).write_text(value)
        self.assertEqual(check_records(self.folder, after_transfer=False), ("id", "base", "b"))
        with self.assertRaises(InventoryError):
            check_records(self.folder, after_transfer=True)
        (self.folder / "submission.lock").touch()
        with self.assertRaises(InventoryError):
            check_records(self.folder, after_transfer=False)
        check_records(self.folder, after_transfer=True)
        (self.folder / "order.lock").write_text("different")
        with self.assertRaises(InventoryError):
            check_records(self.folder, after_transfer=True)


def fixture():
    rng = np.random.default_rng(44)
    im = rng.integers(0, 176, (1200, 540, 3), dtype=np.uint8)
    im[630:650, 303:398] = (30, 50, 225)
    im[630:650, 131:231] = (215, 75, 30)
    gray = cv.cvtColor(im, cv.COLOR_BGR2GRAY)
    return im, (0, tuple(gray[y:y+h, x:x+w] for x, y, w, h in after.PROMPT + after.SIZE))


class DownloadTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        (self.state / "submission.lock").touch()
        self.phone = Mock()
        self.phone.act.side_effect = lambda action, frame: {"seq": frame.seq + 1}
        self.prompt, self.profile = fixture()
        self.home = np.zeros_like(self.prompt)
        self.home[36:55, 30:100:3] = 255
        self.read = Mock(return_value=Page("home"))
        self.report = Mock()
        for obj, name in ((after.time, "sleep"), (after, "daily_bonus"), (after, "progress"),
                          (after, "download_error")):
            ctx = patch.object(obj, name, return_value=None)
            ctx.start()
            self.addCleanup(ctx.stop)

    def run_frames(self, *images, timeout=30):
        self.phone.observe.side_effect = [
            im if isinstance(im, Frame) else Frame(im, PACKAGE, 1080, 2400, i+1)
            for i, im in enumerate(images)]
        return after.reach_home(self.phone, self.state, self.report, self.read,
                                patches=self.profile, timeout=timeout)

    def test_exact_size_color_shift_and_each_digit(self):
        self.assertEqual(after.download_prompt(self.prompt, self.profile), Page("download", (350, 630)))
        moved = np.roll(self.prompt, (2, -1), axis=(0, 1))
        self.assertEqual(after.download_prompt(moved, self.profile).target, (349, 632))
        for x, y, w, h in after.SIZE[1:]:
            changed = self.prompt.copy()
            changed[y:y+h, x:x+w] = 0
            with self.subTest(x=x), self.assertRaises(Unrecognized):
                after.download_prompt(changed, self.profile)
        gray = cv.cvtColor(cv.cvtColor(self.prompt, cv.COLOR_BGR2GRAY), cv.COLOR_GRAY2BGR)
        with self.assertRaises(Unrecognized):
            after.download_prompt(gray, self.profile)
        self.assertIsNone(after.download_prompt(self.prompt // 3, self.profile))

    def test_download_once_then_stable_home(self):
        identity = self.run_frames(self.prompt, self.prompt, self.home, self.home)
        self.assertTrue(identity.owns(self.home))
        self.assertTrue((self.state / "download.lock").exists())
        self.phone.act.assert_called_once()
        self.assertEqual(self.phone.act.call_args.args[0], dict(op="tap", x=700, y=1260))
        self.assertEqual(self.phone.act.call_args.kwargs["frame"].seq, 2)
        self.run_frames(self.home, self.home)
        with self.assertRaises(Unrecognized):
            self.run_frames(self.prompt, self.prompt)
        self.phone.act.assert_called_once()

    def test_break_between_confirmations_or_changed_role(self):
        self.run_frames(self.prompt, self.home, self.home)
        changed = np.roll(self.home, 11, axis=0)
        with self.assertRaises(InventoryError):
            self.run_frames(self.home, changed)
        self.phone.act.assert_not_called()

    def test_missing_ack_does_not_replay(self):
        self.phone.act.side_effect = lambda action, frame: {"seq": frame.seq}
        with self.assertRaises(InventoryError):
            self.run_frames(self.prompt, self.prompt)
        with self.assertRaises(Unrecognized):
            self.run_frames(self.prompt, self.prompt)
        self.phone.act.assert_called_once()

    def test_never_follow_change_device_or_read_input_bars(self):
        self.read.return_value = Page("title", target=(451, 970), start=(451, 970))
        with self.assertRaises(InventoryError):
            self.run_frames(self.home, self.home)
        self.read.reset_mock()
        form = self.home.copy()
        form[520:550, 100:440] = 255
        with self.assertRaises(Unrecognized):
            self.run_frames(form)
        self.read.assert_not_called()
        self.phone.act.assert_not_called()

    def test_title_uses_only_logo_start(self):
        title = Page("title", target=(451, 970), start=(250, 622))
        self.read.side_effect = [title, title, Page("home"), Page("home")]
        self.run_frames(self.home, self.home, self.prompt, self.prompt, self.home, self.home)
        self.assertEqual([c.args[0] for c in self.phone.act.call_args_list], [
            dict(op="tap", x=500, y=1244), dict(op="tap", x=700, y=1260)])

    def test_blocked_form_stale_frame_wrong_app_timeout_and_completed_run(self):
        self.read.return_value = Page("form", (320, 570))
        with self.assertRaises(Unrecognized):
            self.run_frames(self.home)
        f = Frame(self.prompt, PACKAGE, 1080, 2400, 3)
        for seq in ([f, f], [Frame(self.prompt, "browser", 1080, 2400, 1)],
                    [Frame(self.prompt, PACKAGE, 720, 1600, 1)]):
            with self.assertRaises(InventoryError):
                self.run_frames(*seq)
        with self.assertRaises(Unrecognized):
            self.run_frames(timeout=0)
        with patch.object(after, "download_error", return_value=True), self.assertRaises(Unrecognized):
            self.run_frames(self.home)
        (self.state / "grass.lock").touch()
        with self.assertRaises(InventoryError):
            self.run_frames(self.prompt, self.prompt)
        self.phone.act.assert_not_called()

    def test_missing_record_or_unverified_cross_mac_screen(self):
        (self.state / "submission.lock").unlink()
        with self.assertRaises(InventoryError):
            self.run_frames(self.home)
        p = self.state / handoff.RECEIPT
        p.write_text(json.dumps({"binding": "0"*64, "paid_at": "2026-01-01 10:00:00"}))
        p.chmod(0o600)
        with self.assertRaises(Unrecognized):
            self.run_frames(self.home, self.home)
        self.phone.act.assert_not_called()

    def test_untrusted_reference_stops(self):
        sample = self.state / "unverified.png"
        cv.imwrite(str(sample), self.prompt)
        with self.assertRaises(InventoryError):
            after.reference(sample)


class TrialGuardTests(TestCase):
    def test_console_continuation_only_calls_existing_phone(self):
        offer = Mock(after_transfer=True)
        device = Mock(expires=12345)
        existing = Mock()
        existing.resolve.return_value = device
        phone = Mock()
        game = Mock()
        with (patch.dict(os.environ, DRAPO_VM_RESUME="1"),
              patch.dict(sys.modules, {"scripts.vmos_game": game}),
              patch("scripts.vmos_resume.existing", return_value=existing) as client,
              patch("scripts.vmos_android.connect") as connect,
              patch.object(trial, "client", side_effect=AssertionError("fresh order"))):
            connect.return_value.__enter__.return_value = phone
            trial.execute(offer)
            client.assert_called_once_with(after_transfer=True)
            existing.resolve.assert_called_once_with(after_transfer=True)
            device.provision.assert_not_called()
            game.transfer_and_play.assert_not_called()
            offer.take.assert_not_called()
            game.after_transfer.assert_called_once_with(phone, offer.report, device.expires)
            connect.assert_called_once_with(device, offer.report, preserve_geometry=True)
            connect.return_value.__exit__.assert_called_once()

    def test_depart_needs_positive_balance_and_acknowledged_stage(self):
        with TemporaryDirectory() as tmp:
            gate = after.OneRun(Path(tmp))
            for stp in (None, 8, False):
                gate.event({"stamina": stp})
                with self.assertRaises(InventoryError):
                    gate.before("stage", None)
            gate.event({"stamina": 9})
            gate.before("stage", None)
            self.assertFalse(gate.path.exists())
            gate.event({"page": "stage", "sent": False})
            with self.assertRaises(InventoryError):
                gate.before("depart", None)
            gate.event({"page": "stage", "sent": True})
            gate.before("depart", None)
            self.assertTrue(gate.path.exists())
            with self.assertRaises(InventoryError):
                gate.before("depart", None)
            gate.before("results", None)
            gate.before("stage", None)  # final return observation
            other = after.OneRun(Path(tmp))
            other.event({"stamina": 50})
            with self.assertRaises(InventoryError):
                other.before("stage", None)
            other.event({"page": "stage", "sent": True})
            with self.assertRaises(Unrecognized):
                other.before("depart", None)

    def test_per_digit_check_rejects_one_changed_number_or_separator(self):
        rng = np.random.default_rng(55)
        strip = rng.integers(0, 224, (17, 289, 3), dtype=np.uint8)
        self.assertTrue(full_gauge(strip+2, strip))
        self.assertFalse(full_gauge(strip, None))
        for x, w in GLYPHS:
            with self.subTest(column=x):
                changed = strip.copy()
                changed[:, x:x+w] = 0
                self.assertFalse(full_gauge(changed, strip))

    def test_v08_uses_full_character_crop_and_denies_different_role(self):
        image = np.zeros((1200, 540, 3), np.uint8)
        with self.assertRaises(InventoryError):
            V08Identity.capture(image)
        image[44:62, 41:96:4] = 255
        owner = V08Identity.capture(image)
        self.assertTrue(owner.owns(image))
        image[53:62, 41:96] = 0
        self.assertFalse(owner.owns(image))


class VideoTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.phone = V08("offline", "fixture")
        self.phone.size = (720, 1600)
        self.phone.check_game = Mock()

    @staticmethod
    def encode(width, height):
        encoder = av.CodecContext.create("libx264", "w")
        encoder.width, encoder.height = width, height
        encoder.time_base = Fraction(1, 30)
        encoder.pix_fmt = "yuv420p"
        encoder.options = {"tune": "zerolatency", "preset": "ultrafast"}
        packets = []
        for i in range(4):
            image = np.full((height, width, 3), i * 55, np.uint8)
            packets.extend(encoder.encode(av.VideoFrame.from_ndarray(image, format="bgr24")))
        return b"".join(map(bytes, packets))

    async def test_native_video_uses_latest_frame_and_releases_reader(self):
        proc = Mock()
        stopped = Event()
        payload = [self.encode(540, 1200)]

        def read(size):
            if payload:
                return payload.pop()
            stopped.wait(3)
            return b""

        proc.stdout.read1.side_effect = read
        proc.poll.return_value = None
        proc.terminate.side_effect = stopped.set
        with patch("scripts.vmos_android.subprocess.Popen", return_value=proc) as start:
            async with self.phone.video() as source:
                n, video, _ = await source.get(0, 2)
                self.assertGreater(n, 0)
                self.assertGreater(video.to_ndarray(format="bgr24").mean(), 90)
                self.assertIn("--output-format=h264", start.call_args.args[0])
        self.phone.check_game.assert_called_once()
        proc.terminate.assert_called_once()
        proc.stdout.close.assert_called_once()

    async def test_unexpected_video_geometry_never_reaches_the_player(self):
        from drapo.stream import VideoLost
        proc = Mock()
        proc.stdout.read1.side_effect = [self.encode(320, 640), b""]
        with patch("scripts.vmos_android.subprocess.Popen", return_value=proc):
            async with self.phone.video() as source:
                with self.assertRaises(VideoLost):
                    await source.get(0, 2)
                self.assertEqual(source.number, 0)
