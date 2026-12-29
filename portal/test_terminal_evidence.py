from dataclasses import replace
from unittest.mock import patch

from django.test import TestCase

from drapo.vision_agent import RecoveryDecision
from . import test_settlement


class TerminalEvidence(TestCase):
    route = test_settlement.SettlementReplay.route
    read = test_settlement.SettlementReplay.read
    setUp = test_settlement.SettlementReplay.setUp

    def test_same_button_on_two_screens_prefers_proven_last_tap(self):
        intermediate = self.reward.copy()
        intermediate[120:760] = 0
        route = self.route()
        session = route.menu_session
        first = replace(self.tap, win_box=(), gain_box=(200, 150, 400, 280))
        with patch.object(route.memory, "recommend", return_value=None), patch(
                "drapo.vision_agent.recover", side_effect=[first, self.tap, RecoveryDecision("victory", None, None, None)]):
            session.acknowledge(self.read(route, intermediate, 1))
            session.acknowledge(self.read(route, self.reward, 2))
            self.read(route, self.menu, 3)
            session.observed("menu")
            session.progress()
        with patch("drapo.vision_agent.recover", side_effect=[first]) as model:
            intermediate_key = next(k for k in route.memory.edges if k[3].startswith("#"))
            route.memory.history[intermediate_key].successes = 10
            session.acknowledge(self.read(route, intermediate, 4))
            self.assertIsNone(session.pending.replay)
            session.acknowledge(self.read(route, self.reward, 5))
            self.assertEqual(self.read(route, self.menu, 6).choice, "victory")
            model.assert_called_once()

    def test_new_victory_words_require_a_fresh_model_tap_before_replay(self):
        route = self.route()
        session = route.menu_session
        new_reward = self.reward.copy()
        new_reward[360:480] = 255 - new_reward[360:480]
        verdict = RecoveryDecision("victory", None, None, None)
        with patch("drapo.vision_agent.recover", side_effect=[self.tap, verdict]) as model:
            session.acknowledge(self.read(route, new_reward, 1))
            self.assertIsNone(session.pending.replay)
            self.assertEqual(self.read(route, self.menu, 2).choice, "victory")
            session.observed("menu")
            session.progress()
            session.acknowledge(self.read(route, new_reward, 3))
            self.assertEqual(self.read(route, self.menu, 4).choice, "victory")
            session.observed("menu")
            session.progress()
            session.acknowledge(self.read(route, self.reward, 5))
            self.assertEqual(self.read(route, self.menu, 6).choice, "victory")
            self.assertEqual(model.call_count, 2)

    def test_return_with_blank_band_uses_the_informative_rest_of_the_menu(self):
        route = self.route()
        self.menu[96:366] = 0
        session = route.menu_session
        with patch.object(route.memory, "recommend", return_value=None), patch(
                "drapo.vision_agent.recover", side_effect=[self.tap, RecoveryDecision("victory", None, None, None)]):
            session.acknowledge(self.read(route, self.reward, 1))
            self.read(route, self.menu, 2)
            session.observed("menu")
            session.progress()
        with patch("drapo.vision_agent.recover", side_effect=AssertionError("model")):
            session.acknowledge(self.read(route, self.reward, 3))
            changed = self.menu.copy()
            changed[620:660, 140:195] = 0
            self.assertEqual(self.read(route, changed, 4).choice, "victory")

    def test_model_gain_needs_matching_button_proof_and_return_for_local_victory(self):
        moved = self.reward.copy()
        moved[900:1020, 216:324] = moved[780:900, 216:324]
        moved[780:900] = 0
        duplicate = moved.copy()
        duplicate[780:900] = self.reward[780:900]
        lost = moved.copy()
        lost[360:480] = 0
        for start, point, end, expected in (
                (moved, (510, 800), self.menu, "victory"),
                (moved, (500, 700), self.menu, "stop"),
                (duplicate, (510, 800), self.menu, "stop"),
                (lost, (510, 800), self.menu, "stop"),
                (moved, (510, 800), self.unknown, "stop")):
            with self.subTest(point=point, expected=expected):
                route = self.route()
                tap = replace(self.tap, points=point, win_box=(), target_box=(), gain_box=(120, 170, 270, 250))
                with patch.object(route.memory, "recommend", return_value=None), patch(
                        "drapo.vision_agent.recover", side_effect=[tap, RecoveryDecision("stop", None, None, None)]) as model:
                    route.menu_session.acknowledge(self.read(route, start, 1))
                    self.assertEqual(self.read(route, end, 2).choice, expected)
                    self.assertEqual(model.call_count, 1 if expected == "victory" else 2)
