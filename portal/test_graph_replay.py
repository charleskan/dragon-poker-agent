from dataclasses import replace

import numpy as np
from django.test import TestCase

from drapo.vision_agent import RecoveryDecision
from .models import Tenant
from .targets import describe
from .test_semantic_memory import menu
from .visual_memory import Memory


class GraphReplay(TestCase):
    goal = "loadout:3:2:goal-v2"

    def setUp(self):
        self.tenant = Tenant.objects.create(name="A", signature=b"A", provider="vmos",
                                             handover={"vmos": {"installed_code": 42}})
        self.memory = Memory(self.tenant, {})
        self.tap = RecoveryDecision("tap", None, None, None, points=(500, 300),
                                    target_box=(200, 250, 800, 350), intent="choose")

    def learn(self, subject, target, dest, x=500):
        frame = menu(target)
        tap = replace(self.tap, state=subject, target=target, points=(x, 300))
        edge = dict(describe(tap, frame), object=dest, duration_ms=800)
        self.memory.learn(self.goal, frame, "tap", "battle", points=tap.points, edge=edge)

    def lookup(self, frame, previous=None):
        with self.assertNumQueries(0):
            return self.memory.recommend(self.goal, frame, screen=frame, previous=previous)

    def test_graph_disambiguates_live_labels_before_and_after_refresh(self):
        self.learn("home", "OPEN", "list")
        self.learn("list", "ROW", "detail")
        self.learn("detail", "NEXT", "battle")
        screen = np.maximum(menu("ROW", 550), menu("NEXT", 800))
        for persisted in (False, True):
            if persisted:
                self.memory.flush()
                self.memory.refresh()
            self.assertIsNone(self.lookup(screen))
            self.assertEqual(self.memory.last_miss, "ambiguous")
            previous = dict(subject="home", relation="choose", target="OPEN")
            self.assertEqual(self.lookup(screen, previous)[3], (500, 550))
            self.assertEqual(self.memory.last_miss, "")
            self.assertEqual(self.lookup(screen, dict(object="detail"))[3], (500, 800))
            self.assertEqual(self.lookup(menu("NEXT"), previous)[3], (500, 300))

    def test_duplicate_targets_and_missing_labels(self):
        self.assertIsNone(self.lookup(menu("NEW")))
        self.assertEqual(self.memory.last_miss, "no_memory")
        self.learn("list", "ROW", "detail")
        self.assertIsNone(self.lookup(menu("NEW"), dict(object="list")))
        self.assertEqual(self.memory.last_miss, "target_missing")
        self.assertIsNone(self.lookup(np.maximum(menu("ROW"), menu("ROW", 600)), dict(object="list")))
        self.assertEqual(self.memory.last_miss, "ambiguous")

    def test_same_template_different_offsets_and_contradicted_replay(self):
        self.learn("list", "ROW", "detail")
        self.learn("list", "ROW", "detail", x=510)
        point = self.lookup(menu("ROW", 600))
        self.assertEqual(point[3], (510, 600))
        self.memory._contradict(point[-1])
        self.assertEqual(self.lookup(menu("ROW", 600))[3], (500, 600))

    def test_replay_fills_a_previously_unknown_destination(self):
        self.learn("home", "OPEN", "")
        self.memory.flush()
        self.memory.refresh()
        key = self.lookup(menu("OPEN"))[-1]
        self.memory.learn(self.goal, menu("OPEN"), "tap", "battle", replay=key, edge=dict(object="list"))
        self.assertEqual(self.memory.edges[key]["object"], "list")
        self.memory.flush()
        self.memory.refresh()
        self.assertEqual(self.memory.edges[key]["object"], "list")

    def test_unmatched_screen_and_count_once_at_handoff(self):
        self.memory.learn(self.goal, menu("OLD"), "tap", "battle", points=self.tap.points)
        self.assertIsNone(self.lookup(menu("NEW")))
        self.assertEqual(self.memory.last_miss, "visual_mismatch")
        self.memory.nav_miss(self.memory.last_miss)
        self.assertEqual(self.memory.counts["nav_miss_visual_mismatch"], 1)
