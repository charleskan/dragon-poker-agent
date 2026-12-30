import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import numpy as np

from drapo.agent_input import Proposal
from drapo.agent_trace import records, read_trace
from drapo.agent_turn import TurnFallback
from drapo.device import Frame, PACKAGE
from drapo.runtime import Gate
from drapo.semantic import Router
from drapo.window import FrameWindow
from portal import recovery as r
from scripts.check_agent_input import notice, Phone
from scripts.review_agent import review
from tests.test_recovery import row


class AgentFixture:
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.job = uuid4()
        self.status = []
        self.stop = Event()
        self.agent = r.Agent(
            self.folder,
            self.job,
            "run",
            limit=2,
            control=True,
            report=self.status.append,
            cancelled=self.stop.is_set,
            context={"quest": "grass"},
        )
        self.phone = Phone(notice())
        self.rows = [
            row("お知らせ", x=193, y=367, w=148, h=40),
            row("閉じる", x=208, y=699, w=125, h=42),
        ]
        self.patches = []
        for key, value in (
            ("executable", Path("mock")),
            ("_ask", ("notice", "close")),
            ("recognize", self.rows),
        ):
            p = patch.object(r, key, return_value=value)
            setattr(self, key, p.start())
            self.addCleanup(p.stop)

    def ask(self):
        return self.agent.request(image=self.phone.screen.copy(), route="home", window={"frames": 3})

    def last(self):
        return next(records(self.folder))[1]

    def apply(self, p, **kw):
        args = dict(
            phone=self.phone,
            sequence=1,
            identity=self.phone,
            cancelled=self.stop.is_set,
            known=lambda f: not f.image.any(),
            pause=lambda t: None,
        )
        return self.agent.apply_menu(p, **{**args, **kw})


class MenuTests(AgentFixture, TestCase):
    def test_relocates_close_logs_and_only_verifies_after_known_pair(self):
        p = self.ask()
        self.assertIsInstance(p, Proposal)
        self.assertEqual(self.apply(p), ("rescan", 5))
        self.assertEqual(self.phone.inputs, [{"op": "tap", "x": 541, "y": 1440}])
        self.assertTrue(self.last()["acknowledged"])
        self.assertFalse(self.last()["verified"])
        router = Router()
        router.agent = self.agent
        router.window = FrameWindow.menu()
        for n in (1, 2):
            router.window.push(self.phone.screen, at=n, received=n, number=n, sequence=n, cue="home")
            router.decide("home")
            self.assertEqual(self.last()["verified"], n == 2)
        self.assertEqual(self.last()["next"], "home")
        self.phone.screen = notice()
        self.assertEqual(self.ask(), "stop")
        self.assertIn("duplicate", self.status)
        self._ask.assert_called_once()
        self.assertEqual(p.trace.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("お知らせ", p.trace.path.read_text())
        self.assertEqual(self.last()["events"][0]["context"]["tier"], "ultrafast")

    def test_schema_rejects_ambiguous_or_model_specified_coordinates(self):
        file = self.folder / "reply"
        file.write_text('{"scene":"notice","choice":"close"}')
        self.assertEqual(r._read(file, ("close", "stop")), ("notice", "close"))
        for text in (
            '{"scene":"notice","choice":"play_1"}',
            '{"scene":"notice","choice":"close","x":8}',
            '{"choice":"close","choice":"stop","scene":"notice"}',
            '{"scene":"notice","choice":{"op":"tap"}}',
        ):
            file.write_text(text)
            with self.subTest(data=text):
                try:
                    result = r._read(file, ("close", "stop"))
                except ValueError:
                    continue
                self.assertEqual(result, "invalid")
        self._ask.return_value = ("maintenance", "close")
        self.assertEqual(self.ask(), "stop")
        self.assertEqual(self.last()["outcome"], "blocked")
        self.assertEqual(self.phone.inputs, [])

    def test_offline_report_deduplicates_and_rechecks_button_action(self):
        self.apply(self.ask())
        self.agent.resumed("home")
        row = self.last()
        export = self.folder / "page.jsonl"
        export.write_text(json.dumps(row) + "\n")
        [group] = review([self.folder, export])
        self.assertEqual((group["choice"], group["calls"], group["verified"]), ("close", 1, 1))
        self.assertEqual(group["verifiedCases"], [row["id"]])
        row["events"][3]["action"]["x"] += 1
        export.write_text(json.dumps(row) + "\n")
        self.assertEqual(review([export])[0]["verified"], 0)
        row["events"][0]["sha256"] = "0" * 64
        export.write_text(json.dumps(row) + "\n")
        with self.assertRaises(ValueError):
            review([export])

    def test_do_not_offer_ok_shop_duplicates_low_confidence_or_unrelated_buttons(self):
        for button in (
            row("OK", y=700),
            row("はい", y=680),
            row("次へ", y=520),
            row("閉じる", y=522, confidence=0.5),
            row("再試行", y=554),
        ):
            self.recognize.return_value = [self.rows[0], button]
            self.assertFalse(r.menu_view(self.phone.screen).targets)
        self.recognize.return_value = self.rows + [row("閉じる", y=600)]
        self.assertFalse(r.menu_view(self.phone.screen).targets)
        for line in ("引き継ぎ", "購入", "復活", "出発", "決済", "削除"):
            self.recognize.return_value = self.rows + [row(line)]
            self.assertEqual(self.ask(), "stop")
        self._ask.assert_not_called()

    def test_motion_target_substitution_and_protected_confirmation_veto(self):
        p = self.ask()
        self.recognize.side_effect = [self.rows, [self.rows[0], row("購入する", y=700)]]
        self.assertEqual(self.apply(p), ("rescan", 3))
        self.assertEqual(self.last()["outcome"], "target_changed")
        self.assertFalse(self.phone.inputs)

    def test_paid_balance_behind_notice_can_never_enable_input(self):
        self.recognize.return_value = self.rows + [row("有償", confidence=0.5)]
        self.assertFalse(r.menu_view(self.phone.screen).targets)
        for text, confidence in (("有償", 0.9), ("有償購入", 0.5), ("有償コード", 0.5)):
            self.recognize.return_value = self.rows + [row(text, confidence=confidence)]
            self.assertIsNone(r.menu_view(self.phone.screen))

    def test_wrong_sequence_and_game_stopped(self):
        p = self.ask()
        self.phone.seq = 11
        with self.assertRaises(RuntimeError):
            self.apply(p)
        self.assertEqual(self.last()["outcome"], "unverified")
        self.assertFalse(self.phone.inputs)

    def test_lost_ack_never_retries_or_marks_as_success(self):
        p = self.ask()
        self.phone.act = Mock(return_value={"seq": 3})
        with self.assertRaises(RuntimeError):
            self.apply(p)
        self.phone.act.assert_called_once()
        self.assertEqual(self.last()["outcome"], "ack_unknown")
        self.assertFalse(self.last()["acknowledged"])
        self.assertFalse(self.last()["verified"])

    def test_unchanged_after_ack_not_verified(self):
        p = self.ask()
        self.phone.act = Mock(side_effect=self.stuck)
        self.assertEqual(self.apply(p), ("stop", 7))
        self.phone.act.assert_called_once()
        self.assertTrue(self.last()["acknowledged"])
        self.assertFalse(self.last()["verified"])
        self.assertEqual(self.last()["outcome"], "unchanged")

    def stuck(self, *args, **kwargs):
        self.phone.seq += 1
        return {"seq": self.phone.seq}

    def test_cancel_and_local_recognition_supersede_proposal(self):
        p = self.ask()
        self.assertEqual(self.apply(p, known=lambda f: True), ("rescan", 2))
        self.assertEqual(self.last()["outcome"], "superseded")
        self.assertFalse(self.phone.inputs)

    def test_cancellation_between_frames(self):
        p = self.ask()
        self.apply(p, pause=lambda _: self.stop.set())
        self.assertFalse(self.phone.inputs)
        self.assertEqual(self.last()["outcome"], "cancelled")

    def test_log_write_must_succeed_before_dispatch(self):
        p = self.ask()
        with patch.object(p.trace, "add", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.apply(p)
        self.assertEqual(self.phone.inputs, [])
        with p.trace.path.open("ab") as sink:
            sink.write(b'{"event":"result","outcome":"resum')
        self.assertFalse(read_trace(p.trace.path)["verified"])

    def test_slow_menu_observations_may_act_once_only_with_fresh_evidence(self):
        p = self.ask()
        with patch("drapo.agent_input.monotonic", side_effect=[0, 4, 7.7, 7.7, 7.7, 7.7, 7.7, 7.8, 8]):
            self.assertEqual(self.apply(p), ("rescan", 5))
        self.assertEqual(len(self.phone.inputs), 1)

    def test_old_menu_capture_is_rejected_at_dispatch(self):
        p = self.ask()
        with patch("drapo.agent_input.monotonic", side_effect=[0, 4, 7.7, 7.7, 7.7, 9.2]):
            self.assertEqual(self.apply(p), ("stop", 3))
        self.assertEqual(self.phone.inputs, [])
        self.assertFalse(self.last()["verified"])
        self.assertEqual(self.last()["outcome"], "expired")

    def test_read_only_recovery_does_not_offer_actions(self):
        self.agent.control = False
        self._ask.return_value = "loading"
        self.assertEqual(self.ask(), "wait")
        self.assertNotIn("choices", self._ask.call_args.kwargs)
        self.agent.resumed("home")
        self.assertEqual(self.last()["outcome"], "resumed")
        self.assertFalse(self.last()["verified"])
        self.assertFalse(self.last()["action"])

    def test_distinct_stalls_obey_job_budget(self):
        self._ask.return_value = ("loading", "wait")
        for i, expected in enumerate(("wait", "wait", "stop")):
            self.recognize.return_value = [row("お知らせ" + str(i))]
            self.assertEqual(self.ask(), expected)
        self.assertEqual(self._ask.call_count, 2)
        self.assertEqual(len(list(records(self.folder, job=self.job))), 2)
        self.assertEqual(list(records(self.folder, job=uuid4())), [])


class TurnTests(AgentFixture, IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.time = 10
        self.gate = Gate()
        self.window = FrameWindow()
        self.agent_turn = TurnFallback(self.agent, self.stop, lambda: self.time)
        self.skills = Mock()
        self.skills.menu_visible.return_value = False
        self.skills.ticks.return_value = 6
        self.detail = dict(
            y=989,
            marker=0.95,
            enabled=(1, 2, 3, 4),
            hand=[(v, 0.88, 0.12) for v in (3, 7, 10, 6)],
            field=[(2, 0.1, 0.03)] * 7,
        )
        self.detail["field"][3] = (4, 0.75, 0.04)
        self._ask.return_value = ("turn", "play_3")
        self.phone.act = Mock(return_value={"seq": 2})
        self.num = 0

    async def tick(self, dt=0.1, local=False, locked_hand=None):
        self.num += 1
        self.time += dt
        self.gate.update(None, 0.9, self.time)
        frame = Frame(self.phone.screen, PACKAGE, 1080, 2400, 1)
        self.window.push(
            frame.image, at=self.time, received=self.time, number=self.num, sequence=1, cue="unknown"
        )
        return await self.agent_turn.observe(
            frame=frame,
            at=self.time,
            detail=self.detail,
            skills=self.skills,
            window=self.window,
            gate=self.gate,
            eligible=True,
            local=local,
            deadline=70,
            phone=self.phone,
            foreground=lambda _: None,
            reconnects=0,
            locked_hand=locked_hand,
        )

    async def start(self):
        for _ in range(4):
            self.assertIsNone(await self.tick())
        self.assertIsNotNone(self.agent_turn.task)
        await self.agent_turn.task

    async def test_two_post_response_frames_are_required(self):
        await self.start()
        self.assertIsNone(await self.tick())
        self.assertIsNone(await self.tick())
        self.phone.act.assert_not_called()
        seq, board, slot, info = await self.tick()
        self.assertEqual((seq, slot), (2, 3))
        self.assertEqual(info["action"], board.swipe(3, 1080, 2400))
        self.assertTrue(self.gate.locked)
        self.assertFalse(self.last()["verified"])
        self.agent_turn.result(True)
        self.assertEqual(self.last()["outcome"], "played")
        self.assertTrue(self.last()["verified"])
        self.assertEqual(review([self.folder])[0]["verified"], 1)
        self.phone.act.assert_called_once()
        self.assertNotIn("before_input", self.phone.act.call_args.kwargs)

    async def live_turn(self, delay, elapsed=0):
        def act(action, *, frame, before_input):
            self.time += delay
            before_input()
            self.phone.inputs.append(action)
            return {"seq": frame.seq + 1}

        self.phone.live_guard = object()
        self.phone.act.side_effect = act
        await self.start()
        await self.tick()
        await self.tick()
        self.agent_turn.began -= elapsed
        self.skills.ticks.return_value = 3
        result = await self.tick()
        self.phone.act.assert_called_once()
        return result

    async def test_live_authorization_can_expire_the_source_frame_without_ack(self):
        self.assertIsNone(await self.live_turn(.281))
        self.assertFalse(self.phone.inputs)
        self.assertFalse(self.gate.locked)
        self.assertFalse(self.last()["acknowledged"])
        self.assertEqual(self.last()["outcome"], "expired")

    async def test_live_authorization_can_exhaust_turn_time_on_a_fresh_frame(self):
        self.assertIsNone(await self.live_turn(.1, elapsed=1.6))
        self.assertFalse(self.phone.inputs)
        self.assertFalse(self.last()["acknowledged"])
        self.assertEqual(self.last()["outcome"], "expired")

    async def test_live_authorization_within_both_limits_sends_once(self):
        seq, board, slot, _ = await self.live_turn(.1)
        self.assertEqual((seq, slot), (2, 3))
        self.assertEqual(self.phone.inputs, [board.swipe(3, 1080, 2400)])
        self.assertTrue(self.last()["acknowledged"])
        self.agent_turn.result(True)

    async def test_late_answer_logged_without_input(self):
        await self.start()
        await self.tick(dt=12)
        self.phone.act.assert_not_called()
        self.assertEqual(self.last()["choice"], "play_3")
        self.assertEqual(self.last()["outcome"], "expired")

    async def test_depleted_timer_vetoes_slow_reply_like_local_poker_engine(self):
        await self.start()
        self.agent_turn.began -= 2.1
        self.skills.ticks.return_value = 3
        for _ in range(3):
            self.assertIsNone(await self.tick())
        self.phone.act.assert_not_called()
        self.assertEqual(self.last()["outcome"], "expired")

    async def test_local_reader_wins(self):
        await self.start()
        await self.tick(local=True)
        self.phone.act.assert_not_called()
        self.assertEqual(self.last()["outcome"], "superseded")

    async def test_partial_hand_needs_a_proven_change_before_consulting_the_agent(self):
        self.detail["hand"][1] = (7, .70, .03)
        locked = (3, 7, 10, 6)
        for _ in range(5):
            self.assertIsNone(await self.tick(locked_hand=locked))
        self._ask.assert_not_called()
        self.assertIsNone(self.agent_turn.task)
        self.detail["hand"][0] = (8, .92, .12)
        for _ in range(4):
            self.assertIsNone(await self.tick(locked_hand=locked))
        await self.agent_turn.task
        self.assertIsNone(await self.tick(locked_hand=locked))
        self.assertIsNone(await self.tick(locked_hand=locked))
        seq, board, slot, _ = await self.tick(locked_hand=locked)
        self.assertEqual((seq, board.hand, slot), (2, (8, 0, 10, 6), 3))
        self.agent_turn.result(True)
        self.phone.act.assert_called_once()

    async def test_acknowledged_hand_invalidates_an_outstanding_agent_reply(self):
        await self.start()
        self.assertIsNone(await self.tick(locked_hand=(3, 7, 10, 6)))
        self.phone.act.assert_not_called()
        self.assertEqual(self.last()["outcome"], "target_changed")

    async def test_all_unknown_ranks_do_not_consult_or_latch_the_agent(self):
        hand = self.detail["hand"]
        self.detail["hand"] = [(rank, .70, .03) for rank, _, _ in hand]
        for _ in range(5):
            self.assertIsNone(await self.tick())
        self.assertIsNone(self.agent_turn.task)
        self._ask.assert_not_called()
        self.detail["hand"] = hand
        await self.start()
        self.assertIsNone(await self.tick())
        self.assertIsNone(await self.tick())
        seq, board, slot, _ = await self.tick()
        self.assertEqual((seq, board.hand, slot), (2, (3, 7, 10, 6), 3))
        self.agent_turn.result(True)
        self.phone.act.assert_called_once()

    async def test_all_unknown_ranks_invalidate_an_outstanding_agent_reply(self):
        await self.start()
        self.detail["hand"] = [(rank, .70, .03) for rank, _, _ in self.detail["hand"]]
        self.assertIsNone(await self.tick())
        self.phone.act.assert_not_called()
        self.assertEqual(self.last()["outcome"], "target_changed")

    async def test_discontinuous_hand_is_never_replayed(self):
        await self.start()
        await self.tick()
        self.detail["hand"][0] = (8, 0.92, 0.11)
        await self.tick()
        self.phone.act.assert_not_called()
        self.assertEqual(self.last()["outcome"], "target_changed")

    async def test_no_cue_or_partial_tutorial_no_call(self):
        self.detail["enabled"] = (1, 2)
        for _ in range(8):
            await self.tick()
        self._ask.assert_not_called()
        self.assertFalse(list(records(self.folder)))
