from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase, TestCase

from drapo.stream_menu import ScreenObserver
from drapo.vision import Board
from drapo.vision_agent import RecoveryDecision
from .menu_session import MenuSession, NavigationIncomplete
from .models import Tenant
from .test_vmos_play_menu import OfflineStream, tool
from .visual_memory import Memory


class PassiveWaitTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="A", signature=b"a", provider="vmos",
                                            handover={"vmos": {"installed_code": 42}})
        self.memory = Memory(self.tenant, {})
        self.session = MenuSession(clock=lambda: self.now)
        self.image = np.random.default_rng(6).integers(0, 255, (1200, 540, 3), dtype=np.uint8)
        self.wait = RecoveryDecision("wait", None, None, None, ms=5000)

    def see(self, at, image=None, phase="results"):
        self.now = at
        return self.session.read(self.image if image is None else image, goal="goal-v2", options={}, seq=at,
                                 at=at, memory=self.memory, phase=phase, rows=[], reader=None).choice

    def teach(self):
        self.assertEqual(self.see(1), "unknown")
        self.session.accept(self.wait)
        self.now = 5
        self.session.observed("battle")
        self.memory.flush()
        self.memory = Memory(self.tenant, {})
        self.session.progress()

    def test_replay_wakes_for_hand_before_deadline_and_counts_once(self):
        self.teach()
        with self.assertNumQueries(0):
            self.assertEqual(self.see(10), "wait")
            self.assertEqual(self.session.wait_until, 14)
            self.now = 12
            self.session.finish_wait("battle")
            self.session.observed("battle")
        self.assertEqual(self.memory.counts["local_waits"], 1)
        self.assertEqual(self.memory.counts["wait_success"], 1)

    def test_timeout_returns_control_and_only_corrective_input_contradicts_wait(self):
        self.teach()
        self.assertEqual(self.see(10), "wait")
        key = self.session.waiting.replay
        self.assertEqual(self.see(14), "unknown")
        self.assertEqual(self.see(15), "unknown")
        self.assertFalse(self.memory.changes)
        self.session.acknowledge(tool("tap", 100, 500))
        self.assertFalse(self.memory.outcomes[key])
        self.session.observed("menu")
        self.assertNotIn("wait_success", self.memory.counts)

    def test_motion_is_ignored_but_a_new_stable_control_wakes_early(self):
        self.teach()
        self.assertEqual(self.see(10), "wait")
        button = self.image.copy()
        button[400:420, 190:210] = 0
        self.assertEqual(self.see(11, button), "wait")
        button[400:420, 190:210] = 255
        self.assertEqual(self.see(12, button), "wait")
        self.assertEqual(self.see(13, button), "unknown")
        self.session.acknowledge(tool("tap", 370, 340))
        self.assertFalse(self.memory.changes)
        self.session.observed("menu")
        self.assertEqual(self.memory.counts["wait_success"], 1)

    def test_transition_through_verified_gesture_uses_observed_duration(self):
        self.see(1, phase="event_run")
        self.session.accept(self.wait)
        next_view = self.image.copy()
        next_view[200:920] = 0
        self.assertEqual(self.see(3, next_view, phase="event_run"), "unknown")
        self.now = 8
        self.session.acknowledge(tool("tap", 500, 850))
        self.session.accept(tool("finish"))
        self.assertFalse(self.memory.changes)
        self.session.observed("battle")
        key, = [k for k in self.memory.changes if k[2] == "wait"]
        self.assertTrue(key[3].startswith("#"))
        self.assertEqual(self.memory.edges[key]["duration_ms"], 2000)

    def test_motion_wait_learns_outcomes_without_a_static_image(self):
        from .vmos_route import V08Route

        self.assertIsNone(self.session.begin_battle_wait(self.memory, 1))
        self.now = 5
        self.session.finish_wait("battle")
        self.memory.flush()
        peer = Tenant.objects.create(name="B", signature=b"b", provider="vmos",
                                     handover={"vmos": {"installed_code": 42}})
        memory = Memory(peer, {}, goals=V08Route.goals({}))
        with self.assertNumQueries(0):
            self.assertIsNone(memory.wait_for(V08Route.results_key, b"x" * 1024))
            self.assertEqual(self.session.begin_battle_wait(memory, 6), 4000)
            self.now = 8
            self.session.finish_wait("battle")
            self.assertEqual(self.session.begin_battle_wait(memory, 9), 3000)
            self.now = 10
            self.session.finish_wait("results")
            self.session.finish_wait("results")
        self.assertEqual(memory.counts["local_waits"], 2)
        self.assertEqual(memory.counts["wait_success"], 2)
        self.assertEqual({k[3]: e["duration_ms"] for k, e in memory.edges.items()},
                         {"hand": 3000, "stable": 1000})
        self.assertIsNone(Memory(peer, {}, goals=("login",)).wait_for(V08Route.results_key, b""))

    def test_motion_preserves_pending_static_wait_and_model_deadline(self):
        self.see(1)
        self.session.accept(self.wait)
        origin = self.session.waiting
        self.session.begin_battle_wait(self.memory, 2)
        self.now = 3
        self.session.finish_wait("results")
        self.assertIs(self.session.waiting, origin)
        self.assertEqual(self.session.wait_until, 6)
        self.assertEqual(self.see(4), "wait")
        self.now = 5
        self.session.finish_wait("battle")
        self.assertEqual({key[3]: data["duration_ms"] for key, data in self.memory.edges.items()},
                         {"stable": 1000, "battle": 4000})

    def test_review_during_motion_keeps_elapsed_time_until_hand_or_settlement(self):
        for cue in ("battle", "results"):
            with self.subTest(cue=cue):
                memory = Mock()
                key = ("results", "battle_motion", "wait", "hand")
                memory.wait_for.return_value = key, 4000
                session = MenuSession(clock=lambda: self.now)
                observer = ScreenObserver()

                def review(at, value):
                    self.now = at
                    frame = SimpleNamespace(at=at, pixels=np.full((193, 108, 3), value, np.uint8))
                    return observer.ready(frame, session, memory)

                self.assertFalse(review(1, 0))
                self.assertFalse(review(2, 255))
                self.assertTrue(review(35, 0))
                memory.wait_miss.assert_not_called()
                if cue == "battle":
                    self.now = 36
                    session.finish_wait("battle")
                else:
                    session.until = 90
                    session.accept(self.wait)
                    self.assertFalse(review(36, 255))
                    self.assertTrue(review(37, 255))
                memory.wait_started.assert_called_once()
                memory.wait_result.assert_called_once()
                self.assertEqual(memory.wait_result.call_args.args[2:],
                                 ((self.now - 1) * 1000, cue, None, key))
                self.assertIsNone(session.battle_wait)

    def test_motion_interrupted_by_input_downweights_and_reconnect_discards(self):
        self.session.begin_battle_wait(self.memory, 1)
        self.now = 5
        self.session.finish_wait("results")
        self.memory.flush()
        self.memory.refresh()
        self.assertEqual(self.session.begin_battle_wait(self.memory, 6), 4000)
        self.session.discard_frames()
        self.session.finish_wait("battle")
        self.assertFalse(self.memory.changes)
        self.assertEqual(self.session.begin_battle_wait(self.memory, 7), 4000)
        self.assertEqual(self.see(8), "unknown")
        self.session.acknowledge(tool("tap", 100, 500))
        self.session.finish_wait("battle")
        self.assertIsNone(self.session.begin_battle_wait(self.memory, 9))
        self.assertNotIn("wait_success", self.memory.counts)
        self.assertEqual(next(iter(self.memory.changes.values())).failures, 1)

    def test_unconfirmed_and_out_of_scope_pauses_do_not_train(self):
        for phase, decision in (("login", self.wait), ("results", tool("wait")), ("results", tool("screenshot"))):
            self.see(1, phase=phase)
            self.session.accept(decision)
            self.session.observed("battle")
            self.session.progress()
        self.see(1)
        self.session.accept(self.wait)
        self.session.discard_frames()
        self.session.observed("battle")
        self.assertFalse(self.memory.changes)


class StreamWaitTests(OfflineStream, SimpleTestCase):
    async def test_hud_only_defers_after_an_actual_hand_and_a_new_hand_preempts_it(self):
        from drapo.stream import VideoLost

        original = self.get

        async def disconnect(*args):
            if self.number == 8:
                self.get = original
                raise VideoLost()
            return await original(*args)

        async def reopen():
            return self

        self.get = disconnect
        reader = Mock(detail={})
        reader.played.return_value = False
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        self.memory.recommend.return_value = self.memory.wait_for.return_value = None

        def read(_):
            playing = self.number in (1, 12)
            reader.detail["marker"] = .92 if playing else 0
            return hand if playing else None

        def labels(_):
            return {"sp_label": .97, "cpu_seats": 3} if self.number < 12 else {}

        reader.read.side_effect = read
        with patch("drapo.skills.SkillReader.battle_indicators", side_effect=labels), \
             patch("drapo.vision_agent.recover", return_value=tool("stop")) as model, \
             self.assertRaises(NavigationIncomplete):
            await self.run_stream(reader=reader, reopen=reopen)
        self.assertTrue(any(e.get("reconnect") for e in self.events))
        model.assert_called_once()
        self.assertEqual([c.args[0] for c in self.memory.count.call_args_list if c.args[0].startswith("hud_")],
                         ["hud_waits", "hud_hands"])
        self.phone.act.assert_not_called()
        self.assertEqual(self.events[-1]["completed"], 0)

    async def test_hand_between_turns_preempts_wait_without_granting_victory(self):
        reader = Mock(detail={})
        reader.played.return_value = False
        hand = Board((5, 6, 8), (3, 7, 10, 13), 737, .97)
        self.memory.recommend.return_value = None
        key = ("results", "view", "wait", "battle")
        self.memory.wait_for.side_effect = lambda *_: None if self.memory.wait_started.called else (key, 20000)

        def read(_):
            playing = self.number == 1 or self.memory.wait_started.called and not self.memory.wait_result.called
            reader.detail["marker"] = .92 if playing else 0
            return hand if playing else None

        reader.read.side_effect = read
        with patch("drapo.vision_agent.recover", return_value=tool("stop")), self.assertRaises(NavigationIncomplete):
            await self.run_stream(reader=reader)
        self.memory.wait_result.assert_called_once()
        self.assertEqual(self.memory.wait_result.call_args.args[3:], ("battle", None, key))
        self.phone.act.assert_not_called()
        self.assertEqual(self.events[-1]["completed"], 0)
