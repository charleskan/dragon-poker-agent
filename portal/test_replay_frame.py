from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import cv2 as cv
from django.test import TestCase
from django.utils import timezone

from .replay_frame import replay_frame
from . import test_semantic_memory as fixture
from .models import VisualTransition


class TestFrameReplay(TestCase):
    setUp = fixture.SemanticMemory.setUp
    route = fixture.SemanticMemory.route
    demonstrate = fixture.SemanticMemory.demonstrate

    def test_current_memory_on_jpeg_does_not_act_or_train(self):
        image = fixture.menu("TIER")
        created = timezone.now()
        self.demonstrate("A", [(image, self.tap)])
        job = SimpleNamespace(tenant=self.a, created=created, detail={"deckGroup": 1, "spGroup": 2})
        raw = cv.imencode(".jpg", image)[1].tobytes()
        VisualTransition.objects.update(success_count=3)
        before = list(VisualTransition.objects.values())
        with patch("drapo.vision_agent.recover", side_effect=AssertionError):
            result = replay_frame(job, self.quest, raw)
        self.assertEqual(result["shared"]["point"], (500, 300))
        self.assertEqual(result["shared"]["candidates"][0]["target"], "$difficulty")
        self.assertIsInstance(result["shared"]["without_new_examples"], str)
        self.assertIsNone(result["shared"]["prior_action"])
        self.assertTrue(result["shared"]["prior_miss"])
        self.assertNotIn("tiers", str(result))
        self.assertEqual(before, list(VisualTransition.objects.values()))

    def test_transfer_counts_only_earlier_public_controls_without_exposing_labels(self):
        image = fixture.menu("OPEN")
        for name in "BC":
            self.demonstrate(name, [(image, replace(self.tap, target="open-" + name))])
        self.demonstrate("D", [(image, self.tap)])
        self.demonstrate("E", [(image, replace(self.tap, shared=False, target="private"))])
        job = SimpleNamespace(tenant=self.a, created=timezone.now(), detail={})
        self.demonstrate("F", [(image, replace(self.tap, target="late"))])
        result = replay_frame(job, self.quest, cv.imencode(".jpg", image)[1].tobytes())
        self.assertEqual(result["shared"]["transfer"], dict(
            templates=2, events=2, matched_events=2, page_events=2, labels=2,
            descriptions=2, agrees=True, updated_since_start=1, prefix_events=0, prior_transfer=False,
            prior_same_event=False, sibling_links=0, sibling_match=False, corroborated_point=None,
            linked_matches=0, linked_anchors=0, linked_agree=False))
        self.assertNotIn("open-B", str(result))

    def test_prior_waits_only_count_identical_loadouts_on_other_verified_stages(self):
        from .replay_frame import _waits
        from .visual_memory import menu_vector
        from .vmos_scan import activity_snapshot
        route = self.route("A")
        vector = menu_vector(fixture.menu("PREPARING"))
        goal = route.loadout_key(route.loadout)
        route.memory.wait_result(goal, vector, 1700, "battle", None, None)
        route.memory.flush()
        key = ("A", self.quest.until.isoformat())
        tier = dict(name=self.quest.difficulty, stp=12, access="open")
        self.a.activities = activity_snapshot({key: {tier["name"]: tier}}, route.memory.version)
        job = SimpleNamespace(tenant=self.a, created=timezone.now(), detail=route.loadout)
        other = self.route("B").memory
        self.assertEqual(_waits(job, other, vector), dict(wait_stages=1, wait_matches=1, wait_ms=1700))
        self.assertEqual(_waits(job, route.memory, vector)["wait_stages"], 0)
        self.assertEqual(_waits(job, other, bytes(len(vector)))["wait_matches"], 0)
        job.detail = dict(route.loadout, deckGroup=3)
        self.assertEqual(_waits(job, other, vector)["wait_stages"], 0)
        job.detail = route.loadout
        VisualTransition.objects.update(verified=timezone.now())
        self.assertEqual(_waits(job, other, vector)["wait_stages"], 0)
