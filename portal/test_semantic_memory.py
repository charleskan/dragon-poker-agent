"""Replay learned, parameterized menu actions through the worker's actual request path."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import cv2 as cv
import numpy as np
from django.test import TestCase
from django.utils import timezone

from drapo.quests import Quest
from drapo.vision_agent import RecoveryDecision
from .models import Knowledge, Tenant
from .visual_memory import Memory
from .vmos_route import V08Route


def menu(label, y=300):
    image = np.zeros((1200, 540, 3), np.uint8)
    cv.putText(image, label, (130, round(y*1.2)+15), cv.FONT_HERSHEY_SIMPLEX, 1.6, (255,)*3, 3)
    return image


def read(route, image, seq=1):
    return route.request(SimpleNamespace(image=image, number=seq, captured=seq), False, 30)()


class SemanticMemory(TestCase):
    def setUp(self):
        self.a, self.b = (Tenant.objects.create(name=n, signature=n.encode(), provider="vmos",
                                                handover={"vmos": {"installed_code": 42}}) for n in "AB")
        self.quest = Quest("a", "A", "A", 1, 12, "鬼級", timezone.now()+timedelta(days=1))
        self.tap = RecoveryDecision("tap", None, None, None, points=(500, 300), shared=True,
                                    target_box=(200, 250, 800, 350), target="$difficulty",
                                    state="tiers", intent="choose difficulty")

    def route(self, event, difficulty="鬼級", tenant=None, deck=1, sp=2):
        q = replace(self.quest, jp=event, difficulty=difficulty)
        groups = dict(deckGroup=deck, spGroup=sp)
        memory = Memory(tenant or self.a, {}, q, goals=V08Route.goals(groups))
        route = V08Route(memory, None, q)
        route.menu_session.clock = lambda: 6.
        route.loadout = groups
        return route

    def demonstrate(self, event, steps):
        route = self.route(event)
        for seq, (image, tap) in enumerate(steps, 1):
            with patch("drapo.vision_agent.recover", return_value=tap) as model:
                route.menu_session.acknowledge(read(route, image, seq))
                model.assert_called_once()
        route.menu_session.observed("battle")
        route.memory.flush()

    def test_two_independent_events_teach_relocation_but_do_not_substitute_parameters(self):
        for event in "AB":
            first = replace(self.tap, state="events", intent="open", target="$event")
            self.demonstrate(event, [(menu(event), first), (menu("ONI"), self.tap)])
        self.assertEqual(Knowledge.objects.filter(subject="events", object="tiers").count(), 2)
        route = self.route("C", tenant=self.b)
        with patch("drapo.vision_agent.recover") as model, self.assertNumQueries(0):
            action = read(route, menu("ONI", 600))
            model.assert_not_called()
            self.assertEqual(action.points, (500, 600))
            self.assertEqual(route.menu_session.live_tap(action, menu("ONI", 400)).points, (500, 400))
            self.assertIsNone(route.menu_session.live_tap(action, menu("OTHER", 600)))
            route.menu_session.acknowledge(action)
            route.menu_session.observed("battle")
        route.memory.flush()
        self.assertEqual(Knowledge.objects.filter(subject="tiers").values("example").distinct().count(), 2)
        for difficulty, label in (("鬼級", "A"), ("鬼級", "B"), ("竜級", "ONI")):
            other = self.route("C", difficulty)
            with patch("drapo.vision_agent.recover") as model:
                read(other, menu(label))
                model.assert_called_once()
                self.assertIn("events -> open $event -> tiers", other.menu_session.hint)

    def test_parameterized_tap_does_not_become_global_results_memory(self):
        route = self.route("A")
        frame = SimpleNamespace(image=menu("GROUP"), number=1, captured=1)
        with patch("drapo.vision_agent.recover", return_value=replace(self.tap, target="$deck")):
            route.menu_session.acknowledge(route.request(frame, True, 30)())
        route.menu_session.observed("menu")
        route.memory.flush()
        self.assertFalse(self.a.transitions.exists())

    def test_personal_labels_are_bound_to_account_and_requested_groups(self):
        for target, event in (("$deck", "A"), ("$sp", "B")):
            self.demonstrate(event, [(menu("GROUP"), replace(self.tap, target=target))])
            with patch("drapo.vision_agent.recover") as model:
                self.assertEqual(read(self.route(event), menu("GROUP", 600)).points, (500, 600))
                model.assert_not_called()
                for other in (self.route(event, tenant=self.b), self.route(event, deck=2), self.route(event, sp=3)):
                    read(other, menu("GROUP"))
                self.assertEqual(model.call_count, 3)
        self.assertFalse(Knowledge.objects.filter(transition__scope__startswith="g:").exists())

    def test_exploration_reuses_public_route_but_rereads_the_catalogue(self):
        from .menu_session import MenuSession

        session = MenuSession(clock=lambda: 10.)
        memory = Memory(self.a, {}, self.quest)
        first = replace(self.tap, state="lobby", intent="browse", target="MENU")
        second = replace(self.tap, state="selection", intent="open", target="SPECIAL")
        report = RecoveryDecision("record_event", None, None, None)

        def observe(label, seq):
            session.read(menu(label), seq=seq, at=seq, memory=memory, phase="events",
                         goal=f"Scan at {seq}", options={})
            return session.review()

        with patch("drapo.vision_agent.recover", side_effect=[first, second, report]) as model:
            session.acknowledge(observe("MENU", 1))
            session.acknowledge(observe("SPECIAL", 2))
            observe("NEW", 3)
            self.assertTrue(session.observed("event_list"))
            self.assertEqual(model.call_count, 3)
        memory.flush()
        self.assertTrue(Knowledge.objects.filter(subject="lobby", object="selection").exists())
        memory = Memory(self.b, {})
        session.reset()
        with patch("drapo.vision_agent.recover", return_value=report) as model:
            decision = observe("MENU", 1)
            moved = session.ground(decision, menu("MENU", 500), seq=2, at=2)
            self.assertEqual(moved["y"], 600)
            self.assertIsNone(session.ground(decision, menu("CHANGED"), seq=2, at=2))
            observe("MENU", 3)
            model.assert_called_once()
            model.reset_mock()
            session.reset()
            for seq, label in enumerate(("MENU", "SPECIAL"), 1):
                decision = observe(label, seq)
                self.assertEqual(decision.points, (500, 300))
                self.assertTrue(session.ground(decision, menu(label), seq=seq+1, at=seq+1))
                session.acknowledge(decision)
            model.assert_not_called()
            observe("NEW", 3)
            session.observed("event_list")
            observe("MENU", 4)
            self.assertEqual(model.call_count, 2)

    def test_exploration_never_replays_parameters_or_unlabelled_gestures(self):
        from .targets import describe

        image = menu("ROW")
        for target in ("$difficulty", "$event", "$deck", "$sp", ""):
            memory = Memory(self.a, {})
            edge = describe(replace(self.tap, target=target), image)
            memory.learn("events", image, "tap", "event_list", points=self.tap.points, edge=edge)
            self.assertIsNone(memory.recommend("events", image, screen=image))
        memory.learn("events", image, "swipe", "event_list", points=(500, 700, 500, 200))
        memory.learn("events", image, "tap", "event_list", points=(100, 200))
        self.assertIsNone(memory.recommend("events", image, screen=image))
