"""Navigation feedback is scoped to the decision, not to each lookup or frame."""
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.vision_agent import RecoveryDecision
from .menu_session import MenuSession


class NavigationFeedback(SimpleTestCase):
    def setUp(self):
        self.session = MenuSession(clock=lambda: 10.)
        self.memory = Mock(edges={}, last_miss="no_memory")
        self.memory.recommend.return_value = None
        self.memory.wait_for.return_value = None
        self.a, self.b, self.c = np.random.default_rng(3).integers(0, 255, (3, 1200, 540, 3), dtype=np.uint8)
        self.tap = RecoveryDecision("tap", None, None, None, points=(120, 400))
        self.key = ("scope", "cue", "tap", "battle")
        self.replay = ("tap", "battle", None, self.tap.points, self.key)

    def see(self, image, at):
        return self.session.read(image, goal="Enter", options={}, seq=at, at=at, phase="event_run",
                                 reader=None, rows=[], memory=self.memory,
                                 memory_key="loadout:1:2", shared_key="event_run:shared").choice

    def test_count_only_final_lookup_on_handoff(self):
        def miss(scope, *args, **kwargs):
            self.memory.last_miss = "target_missing" if scope.startswith("loadout") else "no_memory"
        self.memory.recommend.side_effect = miss
        self.see(self.a, 1)
        from .screen_log import sanitize_decision
        log = self.session.log = Mock()
        with patch("drapo.vision_agent.recover", return_value=self.tap):
            self.session.recovery()()
        entry = sanitize_decision(log.decision.call_args.kwargs)
        self.assertEqual(entry["memory_miss"], "target_missing")
        self.assertIs(entry["target_box_supplied"], False)
        self.assertNotIn("win_box_supplied", entry)
        self.assertNotIn("target_box_supplied", sanitize_decision({"target_box_supplied": "private"}))
        self.assertNotIn("memory_miss", sanitize_decision({"memory_miss": "private"}))
        self.memory.nav_miss.assert_called_once_with("target_missing")

    def test_shared_hit_after_private_miss_and_passive_wait_are_not_misses(self):
        self.memory.recommend.side_effect = [None, self.replay, None, None]
        self.see(self.a, 1)
        self.assertEqual(self.session.review().points, self.tap.points)
        self.memory.wait_for.return_value = (self.key, 3000)
        self.assertEqual(self.see(self.b, 2), "wait")
        self.memory.nav_miss.assert_not_called()

    def test_predicted_control_already_used_on_route_yields_to_agent(self):
        self.memory.recommend.return_value = self.replay
        self.see(self.a, 1)
        self.session.acknowledge(self.session.review())
        self.memory.recommend.return_value = None
        self.see(self.b, 2)
        self.session.acknowledge(RecoveryDecision("tap", None, None, None, points=(350, 500)))
        self.session.predictions = {"loadout:1:2": ("loadout:1:2", {self.key}, 0)}
        self.memory.match_prediction.return_value = self.replay
        self.assertFalse(self.session.predict(self.c))
        self.memory.nav_miss.assert_not_called()
        self.memory.recommend.return_value = self.replay
        self.see(self.c, 3)
        with patch("drapo.vision_agent.recover", return_value=self.tap) as model:
            self.session.review()
        self.assertIn("already tried", model.call_args.kwargs["goal"])
        self.assertEqual(model.call_args.kwargs["hint"], "")
        self.memory.nav_miss.assert_called_once_with("no_progress")
        self.memory.failed_step.assert_not_called()
        self.session.observed("battle")
        self.see(self.a, 4)
        self.assertFalse(self.session.completed)

    def persistent_view(self):
        from .visual_memory import menu_vector
        from .targets import describe
        from dataclasses import replace
        self.see(self.a, 1)
        self.session.acknowledge(self.tap)
        target = replace(self.tap, target_box=(90, 380, 150, 420))
        self.memory.edges[self.key] = describe(target, self.a)
        self.memory.confirmed = {self.key: menu_vector(self.a)}
        other = np.zeros_like(self.a)
        other[430:530] = self.a[430:530]
        self.session.predictions = {scope: (scope, {self.key}, 0) for scope in self.session.scopes}
        return other

    def test_persistent_control_does_not_identify_unrelated_page(self):
        from .visual_memory import menu_vector
        other = self.persistent_view()
        self.memory.match_prediction.return_value = self.replay
        self.assertFalse(self.session.predict(other))
        self.memory.nav_miss.assert_not_called()
        self.memory.recommend.return_value = self.replay
        self.see(other, 2)
        self.assertIsNone(self.session.learned)
        self.assertEqual(self.session.lookup_miss, "visual_mismatch")
        self.memory.confirmed[self.key] = menu_vector(other)
        self.assertTrue(self.session.predict(other))
        self.see(other, 3)
        self.assertEqual(self.session.replay, self.key)

    def test_persistent_private_target_does_not_hide_new_shared_target(self):
        other = self.persistent_view()
        key = ("shared", "new", "tap", "battle")
        shared = ("tap", "battle", None, (400, 600), key)
        self.memory.recommend.side_effect = [self.replay, shared]
        self.see(other, 2)
        self.assertEqual(self.session.replay, key)
        self.memory.match_prediction.side_effect = [self.replay, shared]
        self.assertTrue(self.session.predict(other))
        self.assertEqual(self.session.predicted, ("event_run:shared", shared))
        self.memory.nav_miss.assert_not_called()

    def test_replay_context_and_feedback(self):
        edge = dict(subject="page", relation="open", target="label", object="list", template=b"x")
        self.memory.edges[self.key] = edge
        self.memory.recommend.return_value = self.replay
        self.see(self.a, 1)
        self.session.acknowledge(self.session.review())
        self.assertEqual(self.see(self.a, 2), "wait")
        self.memory.nav_miss.assert_not_called()
        self.see(self.b, 3)
        self.assertEqual(self.memory.recommend.call_args.kwargs["previous"], edge)
        self.memory.nav_miss.assert_not_called()
        self.see(self.a, 4)
        self.session.acknowledge(self.tap)
        self.memory.nav_miss.assert_called_once_with("no_progress")
        self.memory.failed_step.assert_called_once()

    def test_stale_replay_does_not_penalize_an_unsent_action(self):
        self.memory.edges[self.key] = dict(template=b"x")
        self.memory.recommend.return_value = self.replay
        self.see(self.a, 1)
        with patch("portal.targets.locate", return_value=None):
            self.assertIsNone(self.session.live_tap(self.session.review(), self.b))
        self.memory.nav_miss.assert_called_once_with("stale_frame")
        self.memory.failed_step.assert_not_called()

    def test_shared_edge_does_not_store_private_successor(self):
        for at, (image, subject, shared) in enumerate(((self.a, "public", True), (self.b, "private", False),
                                                      (self.c, "public2", True)), 1):
            self.see(image, at)
            self.session.acknowledge(RecoveryDecision("tap", None, None, None, points=(500, 500),
                                                      state=subject, shared=shared))
        self.session.observed("battle")
        first, second, _ = self.memory.learn.call_args_list
        self.assertEqual(first.kwargs["edge"]["object"], "")
        self.assertEqual(second.kwargs["edge"]["object"], "public2")
