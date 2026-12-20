"""End-of-run failure evidence from the existing VMOS stream, without a phone or network."""
from threading import Event
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.semantic import Journey, Router
from drapo.stream import VideoLost, process
from portal import vmos_unknown
from drapo.vision import HAND_X, Reader


def hand():
    # Draw a Drag cue and four distinct rank glyphs in the reader's 640-wide space.
    reader = Reader()
    image = np.zeros((1422, 640, 3), np.uint8)
    y = 989
    image[y-15:y+15, 270:370][reader.marker > 100] = (0, 220, 240)
    for x, template in zip(HAND_X, reader.templates):
        image[y+169:y+201, x-22:x+22] = (template / 1.55 + 90).astype(np.uint8)[:, :, None]
    return cv.resize(image, (540, 1200), interpolation=cv.INTER_AREA)


class FailureStreamTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.phone = Mock(path="/offline")
        self.phone.call.return_value = {"data": {"foreground": True}}
        self.events = []
        self.role = Mock()
        self.role.owns.return_value = True
        self.log = Mock()
        self.now = 10.
        self.number = self.dropped = 0
        self.image = np.full((1200, 540, 3), 50, np.uint8)
        self.image[::4] = 90
        self.page = "stage"
        self.decode = lambda pixels, w, h, seq: Frame(pixels, PACKAGE, w, h, seq)
        self.route = SimpleNamespace(
            steps=("dungeon", "stage", "depart"), quest=SimpleNamespace(stp=9),
            observed=Mock(), acknowledge=Mock(), candidate=None, ready=lambda *_: False,
            outcome_label=None, outcome=lambda _: None, balance=Mock(return_value=None),
            balance_stable=lambda *_: True, cost_ok=Mock(return_value=True),
            open_for=Mock(return_value=True),
            match=lambda _: (self.page, dict(op="tap", x=200, y=350)) if self.page else None,
        )
        self.runs = Journey(1, steps=self.route.steps)
        self.stop = Event()
        self.args = SimpleNamespace(
            seconds=20, idle=6, runs=1, limit=10, team="mixed", execute=True, launch=False,
            visual_route=self.route, calibrated=self.route, screen_log=self.log,
            identity=self.role, pool_guard=True, router=Router(),
            report=lambda **data: self.events.append(data),
        )
        self.ocr = self.enterContext(patch.object(vmos_unknown, "recognize", return_value=[]))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("Unexpected HTTP")))

    async def get(self, previous, timeout):
        self.now += .25
        self.number += 1
        sample = self.image.copy()
        sample[355, 240] = self.number
        self.latest = sample
        return self.number, sample, self.now

    async def run_stream(self, reopen=None):
        with (patch("drapo.stream.as_frame", side_effect=self.decode),
              patch("drapo.stream.time", SimpleNamespace(monotonic=lambda: self.now)),
              patch("drapo.semantic.Journey", return_value=self.runs)):
            result = await process(self.phone, self, Frame(self.image, PACKAGE, 1080, 2400, 1),
                                   self.args, self.stop, reopen=reopen)
        self.assertEqual(result, 0)
        self.phone.cmd.assert_not_called()
        self.phone.observe.assert_not_called()
        self.ocr.assert_not_called()
        return [event["stopped"] for event in self.events if "stopped" in event]

    def evidence(self, phase, reason):
        self.log.failure.assert_called_once_with(phase, reason)
        return self.log.remember.call_args.args[0]

    async def test_unreadable_stp_records_only_the_last_confirmed_frame(self):
        self.assertEqual(await self.run_stream(), ["stp_unverified"])
        image = self.evidence("stage", "stp_unverified")
        self.assertIs(image, self.latest)
        self.assertEqual(self.route.balance.call_count, 3)
        self.phone.act.assert_not_called()

    async def test_changed_price_keeps_frame_without_an_extra_hud_check(self):
        self.role.owns.return_value = False
        self.route.balance.return_value = (40, 85)
        self.route.cost_ok.return_value = False
        self.assertEqual(await self.run_stream(), ["cost_changed"])
        self.assertIs(self.evidence("stage", "cost_changed"), self.latest)
        self.log.game.confirm.assert_not_called()
        self.phone.act.assert_not_called()

    async def test_game_rejects_stage_after_both_cost_checks_before_tap(self):
        self.route.balance.return_value = (40, 85)
        self.log.game.confirm.return_value = False
        self.assertEqual(await self.run_stream(), ["cost_changed"])
        self.assertEqual(self.route.cost_ok.call_count, 2)
        self.log.game.confirm.assert_called_once_with(self.route.quest)
        self.phone.act.assert_not_called()

    async def test_stage_without_game_uses_existing_cost_checks(self):
        del self.log.game
        self.route.balance.return_value = (40, 85)
        self.args.limit = 1
        self.phone.act.side_effect = lambda action, *, frame: {"seq": frame.seq + 1}
        self.assertEqual(await self.run_stream(), [])
        self.assertEqual(self.route.cost_ok.call_count, 2)
        self.phone.act.assert_called_once()
        self.phone.cmd.assert_not_called()

    async def test_recognition_error_keeps_current_frame_and_original_error(self):
        self.route.match = Mock(side_effect=[None, RuntimeError("recognition failed")])
        with self.assertRaisesRegex(RuntimeError, "recognition failed"):
            await self.run_stream()
        self.assertIs(self.evidence("menu", "stream_error"), self.latest)
        self.assertEqual(self.latest[355, 240, 0], 2)
        self.phone.cmd.assert_not_called()
        self.phone.act.assert_not_called()

    async def test_non_game_and_undecodable_video_clear_previous_pixels(self):
        for bad in (Frame(self.image, "other.app", 1080, 2400, 1), RuntimeError("bad frame")):
            with self.subTest(error=type(bad)):
                self.log.reset_mock()
                self.decode = [Frame(self.image, PACKAGE, 1080, 2400, 1), bad]
                with self.assertRaises(RuntimeError):
                    await self.run_stream()
                self.assertIsNone(self.evidence("menu", "stream_error"))
                self.phone.act.assert_not_called()

    async def test_failed_reconnect_forgets_prior_stream(self):
        async def reopen():
            raise RuntimeError("reopen failed")

        get = self.get
        async def disconnect(previous, timeout):
            if previous:
                raise VideoLost()
            return await get(previous, timeout)

        self.get = disconnect
        with self.assertRaisesRegex(RuntimeError, "reopen failed"):
            await self.run_stream(reopen)
        self.assertIsNone(self.evidence("menu", "stream_error"))

    async def test_unverified_clear_can_record_owned_results_but_cannot_advance(self):
        self.page = "results"
        self.runs.in_battle, self.runs.started = True, 1
        self.assertEqual(await self.run_stream(), ["clear_unverified"])
        self.assertIs(self.evidence("results", "clear_unverified"), self.latest)
        self.phone.act.assert_not_called()

    async def test_owned_hand_keeps_full_frame(self):
        self.runs.commit(("stage", {}))
        self.page = "depart"
        self.args.idle = 2
        battle = hand()
        battle[50, 80] = (0, 150, 200)
        battle[-10, 200] = (120, 80, 0)

        def accept(action, *, frame):
            self.image = battle
            self.page = None
            return {"seq": frame.seq + 1}

        self.phone.act.side_effect = accept
        self.assertEqual(await self.run_stream(), ["no_recognized_action"])
        image = self.evidence("battle", "no_recognized_action")
        self.assertGreater(image.max(), 180)
        np.testing.assert_array_equal(image[50, 80], battle[50, 80])
        np.testing.assert_array_equal(image[-10, 200], battle[-10, 200])
        self.assertEqual(self.phone.act.call_count, 2)

    async def test_battle_without_owned_departure_keeps_admin_evidence(self):
        self.image = hand()
        self.page = None
        self.runs.in_battle, self.runs.started = True, 1
        self.args.idle = 2
        self.phone.act.side_effect = lambda action, *, frame: {"seq": frame.seq + 1}
        self.assertEqual(await self.run_stream(), ["no_recognized_action"])
        self.assertIs(self.evidence("battle", "no_recognized_action"), self.latest)

    async def test_unknown_and_login_use_current_frame_for_local_screening(self):
        self.page = None
        self.args.idle = 1
        self.assertEqual(await self.run_stream(), ["no_recognized_action"])
        self.assertIs(self.evidence("menu", "no_recognized_action"), self.latest)
        self.events.clear()
        self.log.reset_mock()
        self.page = "start"
        self.assertEqual(await self.run_stream(), ["session_conflict"])
        self.assertIs(self.evidence("login", "session_conflict"), self.latest)
        self.phone.act.assert_not_called()

    async def test_log_error_preserves_original_stop_and_exception(self):
        self.route.balance.return_value = (40, 85)
        self.route.open_for.return_value = False
        self.log.failure.side_effect = RuntimeError("database")
        self.assertEqual(await self.run_stream(), ["quest_closed"])
        self.log.reset_mock()
        self.phone.call.side_effect = RuntimeError("foreground")
        with self.assertRaisesRegex(RuntimeError, "foreground"):
            await self.run_stream()
        self.assertIsNone(self.evidence("stage", "stream_error"))

    async def test_manual_stop_and_missing_log_do_not_review_any_frame(self):
        self.stop.set()
        self.assertEqual(await self.run_stream(), [])
        self.stop.clear()
        self.args.screen_log = None
        self.assertEqual(await self.run_stream(), ["stp_unverified"])
        self.ocr.assert_not_called()
        self.log.failure.assert_not_called()
