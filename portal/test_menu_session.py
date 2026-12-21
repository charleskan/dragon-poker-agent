"""Replay delayed transitions independently of the capture window."""
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.vision_agent import RecoveryDecision
from .menu_session import MenuSession
from .visual_memory import menu_vector, similar


class MenuEvidence(SimpleTestCase):
    def setUp(self):
        self.now = 0
        self.session = MenuSession(clock=lambda: self.now)
        self.memory = Mock(edges={})
        self.memory.recommend.return_value = None
        self.a = np.random.default_rng(6).integers(0, 255, (1200, 540, 3), dtype=np.uint8)
        self.b = self.a.copy()
        self.b[320:900] = 40

    def see(self, image):
        self.now += 1
        return self.session.read(image, goal="Enter", options={}, seq=self.now, at=self.now,
                                 phase="event_run", reader=None, rows=[], memory=self.memory).choice

    def tap(self, x):
        self.session.acknowledge(RecoveryDecision("tap", None, None, None, points=(x, 500)))

    def test_delayed_destination_preserves_both_inputs_through_wait_and_finish(self):
        self.see(self.a)
        self.tap(100)
        self.see(self.b)
        self.tap(200)
        self.assertEqual(self.see(self.b), "wait")
        self.assertEqual(self.see(self.b), "unknown")
        self.assertEqual(self.memory.recommend.call_count, 2)
        self.session.accept(RecoveryDecision("wait", None, None, None, ms=2000))
        self.assertEqual(self.see(self.b), "wait")
        self.assertEqual(self.see(self.b), "unknown")
        self.session.accept(RecoveryDecision("finish", None, None, None))
        self.assertFalse(self.session.observed("unknown"))
        self.memory.failed_step.assert_not_called()
        self.memory.learn.assert_not_called()
        self.assertTrue(self.session.observed("battle"))
        self.assertFalse(self.session.observed("battle"))
        first, second = self.memory.learn.call_args_list
        self.assertEqual(first.kwargs["after"], menu_vector(self.b))
        self.assertIsNone(second.kwargs["after"])

    def test_loop_discards_only_the_detour_and_keeps_the_actual_successor(self):
        c = self.a.copy()
        c[140:500] = 90
        for i, image in enumerate((self.a, self.b, c), 1):
            self.see(image)
            self.tap(i * 100)
        self.session.predictions = {"goal": ("goal", frozenset({"discarded"}), 0)}
        self.see(self.b)
        self.assertFalse(self.session.predictions)
        self.assertEqual([(c.args[0].points, c.args[1]) for c in self.memory.failed_step.call_args_list],
                         [((200, 500), "loop"), ((300, 500), "loop")])
        self.assertTrue(self.session.observed("battle"))
        self.memory.learn.assert_called_once()
        self.assertEqual(self.memory.learn.call_args.kwargs["after"], menu_vector(self.b))

    def test_return_to_same_control_after_detour_does_not_reinforce_or_penalize_it(self):
        self.see(self.a)
        self.session.acknowledge(RecoveryDecision("tap", None, None, None, points=(500, 300),
                                                  target_box=(420, 250, 580, 350), target="Open"))
        self.see(self.b)
        self.tap(200)
        changed = self.a.copy()
        changed[740:750, 40:50] = 42
        self.assertTrue(similar(menu_vector(self.a), menu_vector(changed)))
        self.see(changed)
        self.tap(300)
        self.session.observed("battle")
        self.memory.failed_step.assert_not_called()
        self.memory.learn.assert_called_once()
        self.assertEqual(self.memory.learn.call_args.kwargs["points"], (300, 500))

    def test_wait_wakes_on_a_small_change_even_when_the_gesture_search_would_match(self):
        changed = self.a.copy()
        changed[400:420, 190:210] = 0
        self.assertTrue(similar(menu_vector(self.a), menu_vector(changed)))
        self.see(self.a)
        self.tap(100)
        self.see(self.a)
        self.see(self.a)
        self.session.accept(RecoveryDecision("wait", None, None, None, ms=10000))
        self.assertEqual(self.see(self.a), "wait")
        self.assertEqual(self.see(changed), "unknown")
        self.tap(200)
        self.session.observed("battle")
        self.assertEqual(self.memory.learn.call_count, 2)
        self.memory.failed_step.assert_not_called()

    def test_same_replay_candidate_on_changed_view_yields_to_model_without_penalty(self):
        key = ("scope", "cue", "tap", "battle")
        self.memory.recommend.return_value = ("tap", "battle", None, (100, 500), key)
        self.see(self.a)
        self.session.acknowledge(self.session.review())
        changed = self.a.copy()
        changed[400:420, 190:210] = 0
        self.assertEqual(self.see(changed), "unknown")
        wait = RecoveryDecision("wait", None, None, None, ms=1000)
        with patch("drapo.vision_agent.recover", return_value=wait) as model:
            self.assertEqual(self.session.review().choice, "wait")
            model.assert_called_once()
        self.memory.failed_step.assert_not_called()
        self.assertTrue(self.session.observed("battle"))
        self.memory.learn.assert_called_once()
