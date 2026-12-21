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
        first = replace(self.tap, win_box=())
        with patch.object(route.memory, "recommend", return_value=None), patch(
                "drapo.vision_agent.recover", side_effect=[first, self.tap, RecoveryDecision("victory", None, None, None)]):
            session.acknowledge(self.read(route, intermediate, 1))
            session.acknowledge(self.read(route, self.reward, 2))
            self.read(route, self.menu, 3)
            session.observed("menu")
            session.progress()
        with patch("drapo.vision_agent.recover", side_effect=AssertionError("model")):
            intermediate_key = next(k for k in route.memory.edges if k[3].startswith("#"))
            route.memory.history[intermediate_key].successes = 10
            session.acknowledge(self.read(route, intermediate, 4))
            self.assertEqual(session.pending.replay, intermediate_key)
            session.acknowledge(self.read(route, self.reward, 5))
            self.assertEqual(self.read(route, self.menu, 6).choice, "victory")

    def test_return_with_blank_band_still_requires_exact_informative_match(self):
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
            self.assertEqual(self.read(route, self.menu, 4).choice, "victory")
