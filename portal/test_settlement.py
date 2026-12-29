from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from django.test import TestCase

from drapo.quests import CATALOGUE
from drapo.vision_agent import RecoveryDecision
from .menu_session import NavigationIncomplete
from .models import Tenant
from .settlement import confirm_return_menu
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

    def test_private_return_reuses_menu_without_reusing_outcome(self):
        self.tenant.signature = b"role"
        route = self.route()
        gain = replace(self.tap, win_box=(), gain_box=self.tap.win_box)
        frame = SimpleNamespace(image=self.menu, number=2, captured=2)
        with patch("drapo.vision_agent.recover", side_effect=[gain, RecoveryDecision("victory", None, None, None)]):
            route.menu_session.acknowledge(self.read(route, self.unknown, 1))
            self.assertEqual(route.request(frame, True, 50)().choice, "victory")
            confirm_return_menu(route.memory, route.menu_session)
        self.assertEqual(route.memory.counts["win_menu_learned"], 1)
        route.memory.flush()
        for loss in (False, True):
            route = self.route()
            route.battle_seen, route.loss_return = not loss, loss
            session = route.menu_session
            with patch("drapo.vision_agent.recover", return_value=replace(gain, gain_box=(), target="次へ") if loss else gain):
                session.acknowledge(self.read(route, self.unknown, 1))
            with patch("drapo.vision_agent.recover", side_effect=AssertionError("model")):
                self.assertEqual(route.request(frame, not loss, 50)().choice, "finish" if loss else "victory")
            self.assertEqual(session.replay[2:], ("finish", "menu"))
            confirm_return_menu(route.memory, session)
            self.assertEqual(route.memory.counts["loss_menu_replayed" if loss else "win_menu_replayed"], 1)
        for actor, battle, retry in ((b"other", True, False), (b"role", False, False), (b"role", True, True)):
            self.tenant.signature = actor
            route = self.route()
            route.battle_seen = battle
            with patch("drapo.vision_agent.recover", side_effect=[gain, RecoveryDecision("stop", None, None, None)]):
                route.menu_session.acknowledge(self.read(route, self.unknown, 1))
                route.recheck_return = retry
                self.assertEqual(self.read(route, self.menu, 2).choice, "stop")

    def test_same_button_and_return_do_not_prove_a_win(self):
        lost = self.reward.copy()
        lost[360:480] = 0
        for battle, start, end in ((False, self.reward, self.menu), (True, lost, self.menu),
                                   (True, self.reward, self.unknown)):
            route = self.route()
            route.battle_seen = battle
            with patch("drapo.vision_agent.recover", return_value=RecoveryDecision("stop", None, None, None)):
                proposed = self.read(route, start, 1)
                if not battle or start is lost:
                    self.assertEqual(proposed.choice, "stop")
                    self.assertIsNone(route.menu_session.replay)
                    continue
                route.menu_session.acknowledge(proposed)
                self.assertEqual(self.read(route, end, 2).choice, "stop")

    def test_reconnect_without_positive_evidence_never_credits_a_win(self):
        route = self.route()
        lost = self.reward.copy()
        lost[360:480] = 0
        verdict = RecoveryDecision("victory", None, None, None, win_box=self.tap.win_box)
        with patch("drapo.vision_agent.recover", return_value=verdict) as model:
            self.assertEqual(self.read(route, lost, 1).choice, "stop")
            self.assertEqual(model.call_args.kwargs["hint"], "")
            route.menu_session.discard_frames()
            self.assertEqual(self.read(route, self.menu, 2).choice, "stop")
        self.assertFalse(route.memory.changes)

    def test_live_replay_rechecks_the_proof_before_input(self):
        route = self.route()
        tap = self.read(route, self.reward, 1)
        lost = self.reward.copy()
        lost[360:480] = 0
        self.assertIsNone(route.menu_session.live_tap(tap, lost))
        self.assertFalse(route.menu_session.win_confirmed)

    def test_model_tap_tolerates_background_motion_but_not_lost_proof(self):
        route = self.route()
        session = route.menu_session
        with patch.object(route.memory, "recommend", return_value=None), patch(
                "drapo.vision_agent.recover", return_value=self.tap):
            tap = self.read(route, self.reward, 1)
            changed = self.reward.copy()
            changed[500:710] = 0
            self.assertEqual(session.live_tap(tap, changed), tap)
            changed[360:480] = 0
            self.assertIsNone(session.live_tap(tap, changed))
            tap = self.read(route, self.reward, 2)
            with self.assertRaises(NavigationIncomplete):
                session.live_tap(tap, changed)
        self.assertFalse(session.win_confirmed)

    def test_no_unlocated_or_old_gesture_replay_after_confirmed_gain(self):
        for action, points in (("tap", (200, 400)), ("swipe", (200, 400, 300, 200)), ("back", ())):
            with self.subTest(action=action):
                route = self.route()
                session = route.menu_session
                session.win_confirmed = True
                key = ("old", "cue", action, "menu")
                route.memory.edges[key] = {}
                with patch.object(route.memory, "recommend", return_value=(action, "menu", None, points, key)), patch(
                        "drapo.vision_agent.recover", return_value=RecoveryDecision("stop", None, None, None)) as model:
                    self.assertEqual(self.read(route, self.reward, 1).choice, "stop")
                    model.assert_called_once()
                    self.assertIsNone(session.replay)

    def test_model_cannot_use_a_button_as_a_reusable_win(self):
        for tap in (replace(self.tap, win_box=()), replace(self.tap, win_box=self.tap.target_box)):
            route = self.route()
            with patch.object(route.memory, "recommend", return_value=None), patch(
                    "drapo.vision_agent.recover", return_value=tap):
                self.assertEqual(self.read(route, self.unknown, 1).choice, "stop")
                self.assertFalse(route.menu_session.win_confirmed)

    def test_gain_proves_one_round_without_teaching_a_victory_heading(self):
        from .settlement import RETURN_GOAL

        route = self.route()
        scope = route.memory._scopes(RETURN_GOAL)[0]
        before = {k for k in route.memory.edges if k[0] == scope}
        gain = replace(self.tap, gain_box=self.tap.win_box, win_box=())
        with patch("drapo.vision_agent.recover", side_effect=[gain, RecoveryDecision("victory", None, None, None),
                                                             RecoveryDecision("stop", None, None, None)]):
            session = route.menu_session
            session.acknowledge(self.read(route, self.unknown, 1))
            self.assertEqual(self.read(route, self.menu, 2).choice, "victory")
            session.observed("menu")
            session.progress()
            self.assertEqual({k for k in route.memory.edges if k[0] == scope}, before)
            self.assertEqual(self.read(route, self.unknown, 3).choice, "stop")
