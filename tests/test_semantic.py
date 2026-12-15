from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock, patch

import numpy as np

from drapo.adb_runtime import Android
from drapo.device import Frame, PACKAGE
from drapo.quests import SPECIAL
from drapo.semantic import Journey, Router
from drapo.strategies import STRATEGIES, options
from drapo.stream import process
from drapo.tactics import Situation
from drapo.vision import Board
from drapo.window import FrameWindow


IMAGE = np.zeros((240, 108, 3), np.uint8)


class WindowTests(TestCase):
    def setUp(self):
        self.window = FrameWindow()

    def send(self, t, n, cue="deck", key=(), pts=None, age=0.02):
        return self.window.push(
            IMAGE, at=t, number=n, sequence=77, received=t + age, cue=cue, key=key, pts=pts
        )

    def test_contiguous_tail_and_freshness(self):
        self.assertTrue(self.send(1, 1))
        self.assertTrue(self.send(1.08, 2))
        self.assertTrue(self.window.stable(1.11))
        self.assertFalse(self.window.stable(1.51))
        self.send(1.2, 3, "unknown")
        self.assertFalse(self.window.stable(1.21))
        self.send(1.3, 4)
        self.assertFalse(self.window.stable(1.33))
        self.send(1.42, 5)
        self.assertTrue(self.window.stable(1.44))
        self.assertEqual(self.window.facts()["span"], 120)
        self.send(1.53, 6, key=(3,))
        self.assertFalse(self.window.stable(1.54))
        self.send(2.5, 7)
        self.assertEqual(len(self.window.items), 1)

    def test_duplicate_sequence_old_clock_reconnect_and_fence(self):
        self.assertTrue(self.send(1, 1, pts=5))
        self.assertFalse(self.send(1.1, 1, pts=6))
        self.assertFalse(self.send(1.1, 2, pts=4))
        self.assertFalse(self.send(0.8, 2, pts=7))
        self.assertFalse(self.send(1.2, 2, pts=7, age=0.6))
        self.assertFalse(self.send(float("nan"), 2))
        self.assertEqual(self.window.dropped, 5)
        self.window.reset(1.5)
        self.assertFalse(self.send(1.4, 3, pts=7))
        self.assertTrue(self.send(1.7, 4, pts=7))
        self.window.reset(2, reconnect=True)
        self.assertTrue(self.send(2.1, 1, pts=0.01))
        self.assertFalse(self.window.stable(2.11))

    def test_bounded_per_device(self):
        other = FrameWindow()
        for n in range(80):
            self.send(1 + n * 0.025, n)
        self.assertEqual(len(self.window.items), 16)
        self.assertFalse(other.items)
        self.assertFalse(self.window.items[-1].pixels.flags.writeable)
        self.assertEqual(self.window.items[-1].pixels.shape, (193, 108, 3))

    def test_local_dispatch_once_per_transition_without_a_model(self):
        notify, advisor = Mock(), Mock()
        router = Router(notify=notify, advisor=advisor)
        router.window = self.window
        self.send(1, 1)
        self.send(1.2, 2)
        self.assertEqual(router.decide("deck").handler, "inventory")
        self.send(1.4, 3)
        router.decide("deck")
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[2]["span"], 200)
        hand = object()
        self.assertEqual(router.playing(hand, None, True), (hand, None))
        self.assertEqual(router.playing(hand, None, False), (None, None))
        for cue in ("start", "deck", "home", "depart", "results", "hand", "asset21", "unknown"):
            self.assertEqual(router.decide(cue).origin, "local")
        advisor.assert_not_called()
        self.assertEqual(router.counts, {"local": 10, "recovery": 1})

    def test_unknown_or_unrelated_pages_cannot_grant_input(self):
        router = Router()
        for cue in ("other", "deck", "hand", "download_error", "unknown_size"):
            self.assertEqual(router.playing(None, (cue, {"op": "tap"}), True), (None, None))
        self.assertEqual(router.decide("other").handler, "recovery")
        self.assertEqual(router.dispatch("hand", {"recovery": lambda: "stop"}), "stop")

    def test_recovery_requires_stillness_and_verification_once_per_job(self):
        advisor = Mock(return_value="wait")
        verified = Mock(return_value=True)
        router = Router(advisor=advisor)
        for frame in (IMAGE, 255 - IMAGE, IMAGE, IMAGE):
            self.assertEqual(router.recover(frame, verify=verified), "rescan")
        advisor.assert_not_called()
        verified.assert_not_called()
        self.assertEqual(router.recover(IMAGE, verify=verified), "wait")
        self.assertEqual(router.decide("home").handler, "lobby")
        for _ in range(2):
            self.assertEqual(router.recover(IMAGE, verify=verified), "rescan")
        self.assertEqual(router.recover(IMAGE, verify=verified), "stop")
        advisor.assert_called_once()
        verified.assert_called_once()

    def test_unsafe_advice_suppressed_and_protected_frames_never_sent(self):
        for flag in ({"protected": True}, {}, {"verify": lambda: False}, {"loading": True}):
            advisor = Mock()
            router = Router(advisor=advisor)
            for _ in range(7):
                result = router.recover(IMAGE, **flag)
            self.assertEqual(result, "stop")
            advisor.assert_not_called()
        advisor = Mock(return_value="tap")
        router = Router(advisor=advisor)
        for _ in range(3):
            result = router.recover(IMAGE, verify=lambda: True)
        self.assertEqual(result, "stop")
        advisor.assert_called_once()


class FastFramesTests(IsolatedAsyncioTestCase):
    async def replay(self, changed):
        stop = Event()
        board = Board((5, 6, 8), (3, 7, 10, 13), 737, 0.97)
        first = Frame(IMAGE, PACKAGE, 1080, 2400, 81)

        class Source:
            number = dropped = 0
            now = 100.0

            def monotonic(self):
                return self.now

            async def get(self, previous, timeout):
                self.number += 1
                self.now += 0.08 if self.number <= 2 else 1 / 30
                if self.number > 5:
                    stop.set()
                return self.number, object(), self.now

        source = Source()
        phone = Mock(path="/devices/mock")
        phone.name = "mock"

        def foreground(*args):
            source.now += 0.675
            return {"data": {"foreground": True}}

        phone.call.side_effect = foreground
        phone.act.return_value = {"seq": 82}
        args = SimpleNamespace(
            calibrated=SimpleNamespace(),
            seconds=2,
            idle=2,
            limit=1,
            report=Mock(),
            team="mixed",
            execute=True,
            router=Router(),
        )

        def read(_):
            return replace(board, field=(5, 6, 7)) if changed and source.number >= 5 else board

        reader = SimpleNamespace(detail={"marker": 0.92}, read=read)
        with (
            patch("drapo.stream.time", source),
            patch("drapo.stream.as_frame", return_value=first),
            patch("drapo.vision.Reader", return_value=reader),
        ):
            await process(phone, source, first, args, stop)
        return phone, source.number

    async def test_fresh_tail_after_foreground_round_trip_at_30fps(self):
        phone, frames = await self.replay(False)
        phone.act.assert_called_once()
        self.assertEqual(frames, 5)

    async def test_new_hand_during_fresh_tail_cancels_input(self):
        phone, _ = await self.replay(True)
        phone.act.assert_not_called()


class JourneyTests(TestCase):
    def test_only_authorized_departures_even_on_unexpected_order(self):
        j = Journey(1, steps=SPECIAL, require_home=True)
        self.assertFalse(j.allowed(("difficulty",)))
        self.assertFalse(j.allowed(("depart",)))
        j.commit(("special",))
        self.assertTrue(j.allowed(("difficulty",)))
        self.assertFalse(j.allowed(("depart",)))
        j.commit(("difficulty",))
        j.retry_state(("difficulty",), 1)
        self.assertTrue(j.allowed(("depart",)))
        j.retry_state(("event_list",), 2)
        self.assertFalse(j.allowed(("depart",)))
        j.commit(("difficulty",))
        j.commit(("depart",))
        self.assertTrue(j.in_battle)
        self.assertFalse(j.allowed(("depart",)))
        self.assertFalse(j.allowed(("special",)))

    def test_retry_needs_new_role_match(self):
        j = Journey(1, steps=SPECIAL, require_home=True)
        j.commit(("special",))
        j.commit(("difficulty",))
        self.assertEqual(j.retry_state(("startup_timeout",), 10), "wait")
        self.assertFalse(j.home_verified)
        self.assertFalse(j.allowed(("depart",)))
        self.assertFalse(j.allowed(("event_list",)))


class SkillStrategyTests(TestCase):
    def setUp(self):
        self.board = Board((7, 8, 9), (10, 4, 5, 12), 989, 0.95)
        self.info = {"pick": {"slot": 1}, "prefer_absolute": False}
        self.state = Situation(
            skills=("fusion", "none", "none", "none"),
            sp_points=100,
            cpu_only=True,
            sp_ready=True,
            fusion_targets=(7, 9),
            fusion_target=True,
        )

    def test_double_fusion_requires_positive_role_skill_and_two_targets(self):
        policy = STRATEGIES["wcombo"]
        self.assertEqual(policy.choose(self.board, self.state, self.info), "wcombo")
        for change in [
            dict(cpu_only=False),
            dict(sp_ready=False),
            dict(sp_points=99),
            dict(sp_points=None),
            dict(fusion_targets=(7, 7)),
            dict(fusion_targets=(8,)),
            dict(fusion_targets=(7, 11)),
            dict(sp_used=True),
            dict(skills=("attack",) * 4),
        ]:
            self.assertIsNone(policy.choose(self.board, replace(self.state, **change), self.info))
        self.assertIsNone(policy.choose(replace(self.board, field=(7, 7, 9)), self.state, self.info))
        self.assertIsNone(policy.choose(replace(self.board, hand=(8, 4, 5, 12)), self.state, self.info))

    def test_registry_requires_loadout_and_calibration(self):
        def enabled(items, **kw):
            return {s["id"] for s in options(items, **kw) if s["enabled"]}

        self.assertEqual(enabled(["absolute", "shuffle3"]), {"off", "absolute", "both"})
        self.assertNotIn("wcombo", enabled(["absolute", "wcombo"]))
        self.assertEqual(
            enabled(["wcombo", "absolute"], fusion=True), {"off", "absolute", "wcombo", "combined"}
        )
        self.assertEqual(enabled(["wcombo", "wcombo"], fusion=True), {"off"})


class AdapterTests(TestCase):
    def test_local_sequence_package_and_pin_before_input(self):
        device = Android("emulator-5584", "0123456789abcdef")
        device.size = (540, 1200)
        device.sequence = 5
        frame = Frame(IMAGE, PACKAGE, 1080, 2400, 5)
        tap = dict(op="tap", x=410, y=600)
        with patch.object(device, "cmd", return_value=b"0000000000000000") as cmd:
            with self.assertRaisesRegex(RuntimeError, "Wrong device"):
                device.act(tap, frame=frame)
            self.assertEqual(cmd.call_count, 1)
        with patch.object(device, "pin"), patch.object(
            device, "foreground", return_value=PACKAGE
        ), patch.object(device, "cmd") as cmd:
            self.assertEqual(device.act(tap, frame=frame), {"seq": 6})
            cmd.assert_called_once_with("shell", "input", "tap", 205, 300)
            with self.assertRaises(RuntimeError):
                device.act(tap, frame=frame)
            with self.assertRaises(ValueError):
                device.act(dict(tap, x=1080), frame=replace(frame, seq=6))
            self.assertEqual(cmd.call_count, 1)
