"""Replay a rotating, text-poor download screen between transfer and the first lobby."""
import os
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.device import Frame, PACKAGE
from drapo.jev import Box, Decision
from drapo.registration import Unrecognized
from drapo.vision_agent import VisionError
from scripts.vmos_android import V08
from .vmos_visit import VmosVisit


WAIT = Decision("wait", .99, 0, None)


class LoginProgressTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="worker"))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        self.enterContext(patch("portal.vmos_update.mandatory_update", return_value=False))
        self.enterContext(patch("portal.vmos_visit.seen", side_effect=lambda im, key:
                                key == "home" and im[0, 0, 0] == 255))
        self.ocr = self.enterContext(patch("portal.vmos_fallback.recognize", return_value=[]))
        client = self.enterContext(patch("portal.jev_menu.JevClient")).return_value
        client.request_attempted = True
        self.jev = client.decide
        self.jev.return_value = WAIT
        self.gemini = self.enterContext(patch("drapo.vision_agent.recover", return_value=WAIT))
        tenant = SimpleNamespace(pool={"bound": False, "saved": True})
        lease = dict(restored=True, transfer_sent=True, transfer_confirmed=True, download_sent=True)
        self.v = v = VmosVisit(None, Mock(), enrol=Event())
        v.runner = SimpleNamespace(tenant=tenant, current={"phase": "download"}, screen_log=Mock(),
                                   vmos_download=False, vmos_transfer=True)
        v.rental = SimpleNamespace(t=tenant, lease=lease, update=Mock(side_effect=lease.update))
        v.args = SimpleNamespace(vmos_until=time.monotonic() + 300)
        v.guard, v.pause, v.sequence = Event(), Mock(), 0
        v.phone = V08("offline", "test")
        v.phone.check_game = Mock()
        v.phone.cmd = Mock(return_value=b"mInputShown=false")
        v.phone.act = Mock(side_effect=AssertionError("unexpected input"))
        v.phone.observe = Mock(side_effect=self.frames())

    def frames(self):
        # The changing backdrop defeats a stability gate. A lower strip marks progress.
        for seq in range(1, 10):
            image = np.full((1200, 540, 3), 20 * seq, np.uint8)
            image[1090:1112, 90:90 + seq * 40] = (190, 25, 220)
            if seq == 9:
                image[0, 0] = 255
            yield Frame(image, PACKAGE, 1080, 2400, seq)

    def assert_masked(self, image):
        self.assertFalse(image[:35].any())
        self.assertFalse(image[:71, :137].any())
        self.assertFalse(image[-24:].any())
        self.assertTrue(image[500, 270].any())

    def test_jev_wait_on_animated_screen_does_not_require_readable_loading_text(self):
        self.assertEqual(self.v.advance().seq, 9)
        self.jev.assert_called()
        self.gemini.assert_not_called()
        for call in self.jev.call_args_list:
            self.assert_masked(call.args[0])
            if call.kwargs.get("previous") is not None:
                self.assert_masked(call.kwargs["previous"])
        self.v.phone.act.assert_not_called()

    def test_uncertain_jev_rechecks_then_gemini_sees_only_masked_download_history(self):
        self.jev.return_value = Decision("unknown", .99, 0, None)
        calls = Mock()
        calls.attach_mock(self.jev, "jev")
        calls.attach_mock(self.gemini, "gemini")
        self.assertEqual(self.v.advance().seq, 9)
        self.assertEqual([c[0] for c in calls.mock_calls[:2]], ["jev", "jev"])
        self.gemini.assert_called()
        history, = self.gemini.call_args_list[0].args
        self.assertNotIn("options", self.gemini.call_args.kwargs)
        self.assertLessEqual(2, len(history))
        self.assertLessEqual(len(history), 5)
        self.assertEqual([f.seq for f in history], sorted({f.seq for f in history}))
        for frame in history:
            self.assert_masked(frame.image)
        self.v.phone.act.assert_not_called()

    def test_failed_ocr_after_gemini_wait_never_exports_the_frame_or_ends_download(self):
        skipped = []

        def read(image):
            if self.gemini.called and not skipped:
                skipped.append(image[500, 270, 0])
                raise Unrecognized("暫時無法辨認文字")
            return []

        self.jev.return_value = Decision("unknown", .99, 0, None)
        self.ocr.side_effect = read
        self.assertEqual(self.v.advance().seq, 9)
        self.assertEqual(len(skipped), 1)
        for call in self.jev.call_args_list:
            for image in (call.args[0], call.kwargs.get("previous")):
                if image is not None:
                    self.assertNotEqual(image[500, 270, 0], skipped[0])
        for call in self.gemini.call_args_list:
            for frame in call.args[0]:
                self.assertNotEqual(frame.image[500, 270, 0], skipped[0])
        self.v.phone.act.assert_not_called()

    def test_jev_can_wait_on_item_tips_during_download(self):
        self.ocr.return_value = [dict(text="アドバイス 竜石とガチャを紹介", confidence=.95)]
        self.assertEqual(self.v.advance().seq, 9)
        self.jev.assert_called()
        self.gemini.assert_not_called()
        self.v.phone.act.assert_not_called()

    def test_cached_wait_never_skips_credentials(self):
        frames = list(self.frames())
        for frame in frames[1:-1]:
            frame.image[:] = frames[0].image
        self.v.phone.observe.side_effect = frames
        self.ocr.side_effect = [[]] * 5 + [[dict(text="パスキー", confidence=.99)]]
        with self.assertRaises(Unrecognized):
            self.v.advance()
        self.jev.assert_called_once()
        self.assertEqual(self.ocr.call_count, 6)
        self.gemini.assert_not_called()
        self.v.phone.act.assert_not_called()

    def test_purchase_dialog_reaches_jev_and_stop_does_not_tap(self):
        self.ocr.return_value = [dict(text="竜石を購入", confidence=.99)]
        self.jev.return_value = Decision("stop", .99, 0, None)
        with self.assertRaises(Unrecognized):
            self.v.advance()
        self.jev.assert_called_once()
        self.gemini.assert_not_called()
        self.v.phone.act.assert_not_called()

    def test_download_survives_gemini_timeout_without_input(self):
        self.jev.return_value = Decision("unknown", .99, 0, None)
        self.gemini.side_effect = VisionError("timeout", called=True)
        self.assertEqual(self.v.advance().seq, 9)
        self.gemini.assert_called()
        self.v.phone.act.assert_not_called()

    def test_new_close_control_ends_cached_loading_wait(self):
        frames = list(self.frames())
        frames[1].image[:] = frames[0].image
        frames[1].image[360:390, 480:510] = 200
        self.v.phone.observe.side_effect = frames
        self.jev.side_effect = [WAIT, Decision("stop", .99, 0, None)]
        self.assertEqual(self.v.advance().seq, 9)
        self.assertEqual(self.jev.call_count, 2)
        self.gemini.assert_called()
        self.v.phone.act.assert_not_called()

    def test_weak_jev_button_reobserves_before_escalating(self):
        self.jev.return_value = Decision("tap", .76, .91, Box(.2, .6, .35, .65, .84))
        self.assertEqual(self.v.advance().seq, 9)
        self.gemini.assert_called()
        self.assertEqual([f.seq for f in self.gemini.call_args_list[0].args[0]], [1, 2])
        self.v.phone.act.assert_not_called()

    def test_initial_wait_does_not_override_a_later_session_conflict(self):
        conflict = [dict(text="別の端末でログイン", confidence=.99)]
        self.ocr.side_effect = lambda image: conflict if self.jev.called else []
        self.jev.side_effect = [WAIT, Decision("stop", .99, 0, None)]
        with self.assertRaises(Unrecognized):
            self.v.advance()
        self.assertEqual(self.jev.call_count, 1)
        self.gemini.assert_not_called()
        self.v.phone.act.assert_not_called()

    def test_password_and_keyboard_stop_before_either_model(self):
        for text, keyboard in (("パスワード", False), ("引き継ぎコード", False), ("", True)):
            with self.subTest(text=text, keyboard=keyboard):
                self.v.sequence = 0
                self.v.phone.observe.side_effect = self.frames()
                self.v.phone.cmd.return_value = b"mInputShown=true" if keyboard else b"mInputShown=false"
                self.ocr.return_value = [{"text": text, "confidence": .99}] if text else []
                with self.assertRaises(Unrecognized):
                    self.v.advance()
                self.jev.assert_not_called()
                self.gemini.assert_not_called()
                self.v.phone.act.assert_not_called()

    def slow_download(self):
        # Ten seconds between captures, without aging any individual frame.
        def pause(seconds):
            clock.return_value += 10

        clock = self.enterContext(patch("time.monotonic", return_value=time.monotonic()))
        self.enterContext(patch("portal.vmos_fallback.monotonic", clock))
        self.v.pause = pause
        self.v.args.vmos_until = clock.return_value + 300
        return clock.return_value

    def test_resumed_download_keeps_the_longer_budget_until_first_home(self):
        started = self.slow_download()
        self.assertEqual(self.v.advance().seq, 9)
        self.assertGreater(time.monotonic() - started, 55)
        self.v.phone.act.assert_not_called()

    def test_slow_inspection_discards_expired_frame_and_resumes_with_fresh_evidence(self):
        def read(image):
            if self.v.sequence == 1:
                self.v.pause(10)
            return []

        self.slow_download()
        self.ocr.side_effect = read
        self.assertEqual(self.v.advance().seq, 9)
        self.jev.assert_called()
        first = self.jev.call_args_list[0]
        self.assertGreater(first.args[0][500, 270, 0], 20)
        self.assertIsNone(first.kwargs.get("previous"))
        self.gemini.assert_not_called()
        self.v.phone.act.assert_not_called()

    def test_wait_cannot_extend_the_lease_deadline(self):
        self.v.args.vmos_until = self.slow_download() + 15
        with self.assertRaises(Unrecognized):
            self.v.advance()
        self.assertGreaterEqual(time.monotonic(), self.v.args.vmos_until)
        self.v.phone.act.assert_not_called()
