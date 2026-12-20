from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from django.test import TestCase

from drapo.quests import CATALOGUE
from drapo.vision_agent import RecoveryDecision
from .models import Tenant
from .visual_memory import Memory
from .vmos_route import V08Route


class SettlementReplay(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="T", provider="vmos", handover={"vmos": {"installed_code": 42}})
        self.reward, self.menu, self.unknown = np.random.default_rng(3).integers(
            0, 255, (3, 1200, 540, 3), dtype=np.uint8)
        self.tap = RecoveryDecision("tap", None, None, None, points=(500, 700),
                                    target_box=(400, 650, 600, 750), win_box=(300, 300, 700, 400))
        route = self.route()
        with patch("drapo.vision_agent.recover", side_effect=[self.tap, RecoveryDecision("victory", None, None, None)]):
            route.menu_session.acknowledge(self.read(route, self.reward, 1))
            self.assertEqual(self.read(route, self.menu, 2).choice, "victory")
            route.menu_session.observed("menu")
        route.memory.flush()

    def route(self):
        quest = CATALOGUE["grass"]
        route = V08Route(Memory(self.tenant, {}, quest, goals=V08Route.goals({})), None, quest)
        route.battle_seen = True
        route.menu_session.clock = lambda: 1.
        return route

    def read(self, route, image, seq):
        frame = SimpleNamespace(image=image, number=seq, captured=seq)
        return route.menu_session.accept(route.request(frame, True, 50)())

    def test_confirmed_result_and_return_replay_across_jobs(self):
        route = self.route()
        with patch("drapo.vision_agent.recover", side_effect=AssertionError("model")), self.assertNumQueries(0):
            route.menu_session.acknowledge(self.read(route, self.reward, 1))
            self.assertEqual(self.read(route, self.menu, 2).choice, "victory")
            self.assertEqual(route.memory.counts["result_replays"], 2)
            route.menu_session.observed("menu")
            route.menu_session.progress()
            self.assertIsNone(route.menu_session.pending)

    def test_same_button_and_return_do_not_prove_a_win(self):
        lost = self.reward.copy()
        lost[360:480] = 0
        for battle, start, end in ((False, self.reward, self.menu), (True, lost, self.menu),
                                   (True, self.reward, self.unknown)):
            route = self.route()
            route.battle_seen = battle
            with patch("drapo.vision_agent.recover", return_value=RecoveryDecision("stop", None, None, None)):
                route.menu_session.acknowledge(self.read(route, start, 1))
                self.assertEqual(self.read(route, end, 2).choice, "stop")
