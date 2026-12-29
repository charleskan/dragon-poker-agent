from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import cv2 as cv
from django.test import TestCase
from django.utils import timezone

from drapo.quests import CATALOGUE
from .cloud_vision import event_key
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
            prior_same_event=False, sibling_links=0, sibling_match=False,
            sibling_points=0, depart_panel=False, depart_hits=0,
            linked_matches=0, linked_anchors=0, linked_agree=False))
        self.assertNotIn("open-B", str(result))
        normal = replay_frame(job, CATALOGUE["grass"], cv.imencode(".jpg", image)[1].tobytes())
        self.assertEqual(normal["shared"]["transfer"]["page_events"], 0)

    def test_sibling_departure_counts_only_the_detected_panel(self):
        image = fixture.menu("OPEN", 540)
        tap = replace(self.tap, target="advance", points=(700, 540), target_box=(200, 490, 800, 590))
        self.demonstrate("A", [(image, tap)])
        source = dict(jp="A", level=self.quest.difficulty, row=1, cost=12, until=self.quest.until.isoformat())
        key = event_key(source, vmos=True)
        self.a.activities = dict(build="42", keys=[key], events={key: source})
        quest = replace(self.quest, difficulty="神級", vmos_event=True)
        job = SimpleNamespace(tenant=self.a, created=timezone.now(), detail={})
        raw = cv.imencode(".jpg", image)[1].tobytes()

        def inspect(panel):
            with patch("portal.vmos_panels.seen", side_effect=lambda im, name: name == panel):
                data = replay_frame(job, quest, raw)["shared"]["transfer"]
            return data["sibling_points"], data["depart_panel"], data["depart_hits"]

        self.assertEqual(inspect("depart_414"), (1, True, 1))
        self.assertEqual(inspect("depart"), (1, True, 0))
        self.assertEqual(inspect(None), (1, False, 0))
        VisualTransition.objects.update(consecutive_failures=1)
        self.assertEqual(inspect("depart_414"), (0, False, 0))
