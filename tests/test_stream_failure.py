"""End-of-run failure evidence from the existing VMOS stream, without a phone or network."""
from threading import Event
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.semantic import Journey, Router
from drapo.stream import process
from portal import vmos_unknown
from portal.test_preview_image import hand


class FailureStreamTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.phone = Mock(path="/offline")
        self.phone.cmd.return_value = b"mInputShown=false"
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
            identity=self.role, pool_guard=True, router=Router(), live_frame=Mock(),
            report=lambda **data: self.events.append(data),
        )
        self.ocr = self.enterContext(patch.object(vmos_unknown, "recognize", return_value=[]))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("Unexpected HTTP")))

    async def get(self, previous, timeout):
        self.now += .25
        self.number += 1
        sample = self.image.copy()
        sample[355, 240] = self.number
        return self.number, sample, self.now

    async def run_stream(self):
        with (patch("drapo.stream.as_frame", side_effect=lambda pixels, w, h, seq: Frame(pixels, PACKAGE, w, h, seq)),
              patch("drapo.stream.time", SimpleNamespace(monotonic=lambda: self.now)),
              patch("drapo.semantic.Journey", return_value=self.runs)):
            result = await process(self.phone, self, Frame(self.image, PACKAGE, 1080, 2400, 1), self.args, self.stop)
        self.assertEqual(result, 0)
        for request in self.phone.cmd.call_args_list:
            self.assertEqual(request.args, ("shell", "dumpsys", "input_method"))
        self.phone.observe.assert_not_called()
        return [event["stopped"] for event in self.events if "stopped" in event]

    def evidence(self, phase, reason):
        self.log.failure.assert_called_once()
        self.assertEqual(self.log.failure.call_args.args, (phase, reason))
        return self.log.failure.call_args.kwargs["image"]

    async def test_unreadable_stp_records_only_the_last_confirmed_frame(self):
        self.ocr.return_value = [{"text": "p@", "confidence": .01}, {"text": "@abc", "confidence": .01}]
        self.assertEqual(await self.run_stream(), ["stp_unverified"])
        image = self.evidence("stage", "stp_unverified")
        expected = self.image.copy()
        expected[355, 240] = self.number
        np.testing.assert_array_equal(image, expected)
        self.assertEqual(self.route.balance.call_count, 3)
        self.ocr.assert_called_once()
        self.phone.act.assert_not_called()

    async def test_changed_price_with_wrong_owner_never_records_pixels(self):
        self.role.owns.return_value = False
        self.route.balance.return_value = (40, 85)
        self.route.cost_ok.return_value = False
        self.assertEqual(await self.run_stream(), ["cost_changed"])
        self.assertIsNone(self.evidence("stage", "cost_changed"))
        self.log.game.confirm.assert_not_called()
        self.ocr.assert_not_called()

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

    async def test_superseded_confirmation_cannot_supply_pixels(self):
        def changed(*_):
            self.number += 1  # a newer, unread frame arrived during the price check
            return False

        self.route.balance.return_value = (40, 85)
        self.route.cost_ok.side_effect = changed
        self.assertEqual(await self.run_stream(), ["cost_changed"])
        self.assertIsNone(self.evidence("stage", "cost_changed"))
        self.ocr.assert_not_called()

    async def test_visible_keyboard_withholds_the_entire_frame(self):
        self.phone.cmd.return_value = b"mInputShown=true"
        self.assertEqual(await self.run_stream(), ["stp_unverified"])
        self.assertIsNone(self.evidence("stage", "stp_unverified"))
        self.ocr.assert_not_called()

    async def test_input_field_vetoes_a_recognized_menu_before_ocr(self):
        self.image[433:469, 120:420] = 255
        self.assertEqual(await self.run_stream(), ["stp_unverified"])
        self.assertIsNone(self.evidence("stage", "stp_unverified"))
        self.ocr.assert_not_called()

    async def test_prompt_veto_and_ocr_failure_retain_only_the_reason(self):
        for response in ([{"text": "パスワード"}], [{"text": "課金"}], [{"text": "機種変更"}],
                         [{"text": "購入しますか？", "confidence": .95}], ValueError("private")):
            with self.subTest(response=response):
                self.events.clear()
                self.log.reset_mock()
                self.ocr.side_effect = [response]
                self.route.balance.return_value = (3, 85)
                self.assertEqual(await self.run_stream(), ["stp_unavailable"])
                self.assertIsNone(self.evidence("stage", "stp_unavailable"))
                self.assertNotIn("private", str(self.log.failure.call_args))

    async def test_unverified_clear_can_record_owned_results_but_cannot_advance(self):
        self.page = "results"
        self.runs.in_battle, self.runs.started = True, 1
        with patch("portal.vmos_panels.seen", side_effect=lambda _, panel: panel == "results"):
            self.assertEqual(await self.run_stream(), ["clear_unverified"])
        self.assertIsNotNone(self.evidence("results", "clear_unverified"))
        self.phone.act.assert_not_called()

    async def test_owned_hand_keeps_full_frame_even_with_live_preview_off(self):
        self.args.live_frame = None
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

    async def test_battle_without_owned_departure_does_not_record_hand(self):
        self.image = hand()
        self.page = None
        self.runs.in_battle, self.runs.started = True, 1
        self.args.idle = 2
        self.phone.act.side_effect = lambda action, *, frame: {"seq": frame.seq + 1}
        self.assertEqual(await self.run_stream(), ["no_recognized_action"])
        self.assertIsNone(self.evidence("battle", "no_recognized_action"))
        self.ocr.assert_not_called()

    async def test_idle_unknown_or_session_conflict_never_supplies_an_old_image(self):
        self.page = None
        self.args.idle = 1
        self.assertEqual(await self.run_stream(), ["no_recognized_action"])
        self.assertIsNone(self.evidence("menu", "no_recognized_action"))
        self.events.clear()
        self.log.reset_mock()
        self.page = "start"
        self.assertEqual(await self.run_stream(), ["session_conflict"])
        self.assertIsNone(self.evidence("login", "session_conflict"))
        self.ocr.assert_not_called()

    async def test_log_error_preserves_original_stop_and_exception(self):
        self.route.balance.return_value = (40, 85)
        self.route.open_for.return_value = False
        self.log.failure.side_effect = RuntimeError("database")
        self.assertEqual(await self.run_stream(), ["quest_closed"])
        self.log.reset_mock()
        self.phone.call.side_effect = RuntimeError("foreground")
        with self.assertRaisesRegex(RuntimeError, "foreground"):
            await self.run_stream()
        self.assertIsNone(self.evidence("menu", "stream_error"))

    async def test_manual_stop_and_missing_log_do_not_review_any_frame(self):
        self.stop.set()
        self.assertEqual(await self.run_stream(), [])
        self.stop.clear()
        self.args.screen_log = None
        self.assertEqual(await self.run_stream(), ["stp_unverified"])
        self.ocr.assert_not_called()
        self.log.failure.assert_not_called()
