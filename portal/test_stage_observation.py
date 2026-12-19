"""Only a legible STP price for the selected stage can contradict its recorded cost."""
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from drapo.jev import Box, Decision
from drapo.quests import CATALOGUE, Quest
from drapo.registration import Unrecognized
from drapo.semantic import Journey
from .cloud_vision import CloudRoute
from .test_cloud import label, screen
from .tests import synthetic_identity
from .vmos_route import NavigationIncomplete, V08Route


class StageObservation(SimpleTestCase):
    def setUp(self):
        self.identity = synthetic_identity()
        self.frame = screen(self.identity)
        self.memory = Mock()
        self.ocr = self.enterContext(patch("portal.cloud_vision.recognize"))
        self.enterContext(patch("portal.menu_session.recognize", self.ocr))
        self.jev = self.enterContext(patch("portal.jev_menu.read_menu"))
        self.quest = CATALOGUE["grass"]
        self.heading = label("冒険をはじマローン!", 274, 265)
        self.cost = label("STP最大12消費全3戦", 305, 316)
        self.ocr.return_value = [self.heading, self.cost]

    def probe(self, quest, *, permit=False, route=CloudRoute):
        runs = Journey(1, require_home=True, steps=quest.steps)
        runs.home_verified = runs.entered_menu = True
        runs.permit = permit
        self.route = route(self.memory, self.identity, quest)
        y = 275 + quest.row * 115 + (17 if quest.event else 0)
        self.jev.return_value = Decision(quest.steps[-2], .99, .99, Box(.51, (y-12)/1200, .73, (y+12)/1200, .99))
        self.route.probe(self.frame, runs, False, lambda: None, lambda: False)
        return self.route.match(self.frame)

    def test_matching_price_only_proposes_the_stage(self):
        self.cost["text"] = "STP最大9消費全3戦"
        self.assertEqual(self.probe(self.quest)[0], "stage")
        self.assertEqual(self.probe(self.quest, route=V08Route)[0], "stage")
        self.assertFalse(self.memory.game.mock_calls)

    def test_changed_price_ends_probe_before_creating_a_tap(self):
        with self.assertRaisesRegex(Unrecognized, "體力消耗"):
            self.probe(self.quest)
        self.memory.game.dispute.assert_called_once_with(self.quest, 12)
        self.assertIsNone(self.route.candidate)
        self.memory.inspect.assert_not_called()

    def test_event_needs_matching_difficulty_and_active_period(self):
        quest = Quest("scan-x", "魔法祭", "魔法祭", 1, 24, "上級", timezone.now() + timedelta(days=1))
        heading = label("魔法祭【初級】", 274, 380)
        self.ocr.return_value = [heading, label("STP最大", 305, 431), label("60消費全3戦", 400, 431)]
        self.assertIsNone(self.probe(quest))
        self.memory.game.dispute.assert_not_called()
        heading["text"] = "魔法祭【上級】"
        self.assertIsNone(self.probe(replace(quest, until=timezone.now() - timedelta(days=1))))
        self.memory.game.dispute.assert_not_called()
        with self.assertRaises(Unrecognized):
            self.probe(quest)
        self.memory.game.dispute.assert_called_once_with(quest, 60)

    def test_v08_event_proposal_with_changed_cost_does_not_create_a_tap(self):
        from drapo.vision_agent import RecoveryDecision
        from .vmos_play_menu import propose

        quest = Quest("scan-x", "Artist X", "Artist X", 0, 120, "Hard+", timezone.now()+timedelta(days=1))
        runs = Journey(1, steps=quest.steps)
        runs.entered_menu = True
        route = V08Route(self.memory, self.identity, quest)
        selection = RecoveryDecision("select_level", None, None, None, points=(423, 350), stp=40)
        with self.assertRaises(NavigationIncomplete):
            propose(route, self.frame, runs, selection)
        self.memory.game.dispute.assert_called_once_with(quest, 40)
        self.assertIsNone(route.candidate)
        propose(route, self.frame, runs, replace(selection, stp=120))
        self.assertEqual(route.match(self.frame)[0], "difficulty")

    def test_no_dispute_on_uncertain_read_departure_or_foreign_role(self):
        for rows in ([self.heading], [self.heading, self.cost, self.cost],
                     [self.heading, self.heading, self.cost], [self.heading, dict(self.cost, confidence=.3)],
                     [self.heading, dict(self.cost, y=431)], [self.heading, dict(self.cost, text="最大12")]):
            self.ocr.return_value = rows
            self.assertIsNone(self.probe(self.quest))
        self.ocr.return_value = [self.heading, self.cost]
        self.assertIsNone(self.probe(self.quest, permit=True))
        self.frame.image[35:55, 18:126] = 0
        self.assertIsNone(self.probe(self.quest))
        self.memory.game.dispute.assert_not_called()

    def test_contrast_reread_can_detect_a_price_change(self):
        self.ocr.side_effect = [[label("クエスト", 280, 143), self.cost], [self.heading, self.cost]]
        self.memory.classify_menu.return_value = "stage", b""
        with self.assertRaises(Unrecognized):
            self.probe(self.quest)
        self.memory.game.dispute.assert_called_once_with(self.quest, 12)
        self.memory.inspect.assert_not_called()
