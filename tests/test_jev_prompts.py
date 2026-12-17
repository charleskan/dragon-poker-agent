"""The model can only propose actions appropriate to the current grassland phase."""
from unittest import TestCase

from drapo.jev_prompts import questions
from drapo.quests import CATALOGUE


class PhaseQuestions(TestCase):
    def test_choices_are_scoped_to_the_phase(self):
        phases = {
            "home": {"dungeon", "everyone", "area", "scroll", "stage"},
            "everyone": {"everyone"},
            "areas": {"area", "scroll"},
            "stage": {"stage"},
            "confirm": {"depart"},
            "battle": {"play", "between", "clear", "results"},
            "results": {"results"},
            "return": {"returned", "teammates"},
        }
        passive = {"between", "clear", "returned", "unknown", "unknown_notice"}
        for phase, allowed in phases.items():
            with self.subTest(phase=phase):
                packet = questions(phase)
                allowed = allowed | {"unknown"}
                self.assertIn("observation only", packet["valid"]["unknown"])
                for hazard in ("payment", "download", "login", "session conflict", "ambiguous"):
                    self.assertIn(hazard, packet["valid"]["unknown"])
                if phase in ("home", "everyone", "areas", "stage"):
                    allowed = allowed | {"unknown_notice"}
                    self.assertIn("閉じる", packet["criteria"]["unknown_notice"])
                    for hazard in ("payment", "download", "login", "session conflict", "ambiguous"):
                        self.assertIn(hazard, packet["valid"]["unknown_notice"])
                self.assertEqual(set(packet), {"instructions", "criteria", "valid", "target"})
                self.assertEqual(set(packet["criteria"]), allowed | {"wait", "stop"})
                self.assertEqual(set(packet["valid"]), allowed)
                self.assertEqual(set(packet["target"]), allowed - passive)
                for key in ("criteria", "valid", "target"):
                    descriptions = packet[key].values()
                    self.assertTrue(all(isinstance(text, str) and text.strip() for text in descriptions))
                    self.assertEqual(len(descriptions), len(set(descriptions)))
                for hazard in ("payment", "defeat", "login"):
                    self.assertIn(hazard, packet["criteria"]["stop"].lower())
        with self.assertRaises(ValueError):
            questions("retry")

    def test_exact_stage_and_confirmation(self):
        quest = CATALOGUE["grass"]
        for phase in ("stage", "home"):
            packet = questions(phase)
            for key in ("criteria", "valid"):
                text = packet[key]["stage"]
                self.assertIn(quest.jp, text)
                self.assertIn(f"STP最大{quest.stp}消費", text)
                self.assertRegex(text, rf"(?i)current STP.*(?:at least|>=|≥)\s*{quest.stp}\b")
        confirm = questions("confirm")
        for key in ("criteria", "valid"):
            self.assertIn(quest.jp, confirm[key]["depart"])
            self.assertIn("はじまりの草原", confirm[key]["depart"])
        self.assertIn("OK", confirm["target"]["depart"])

    def test_missed_clear_needs_both_grassland_reward_deltas(self):
        battle = questions("battle")
        witnessed = questions("results")
        for delta in ("+9", "+225"):
            self.assertNotIn(delta, battle["criteria"]["results"])
            self.assertIn(delta, battle["valid"]["results"])
            self.assertNotIn(delta, witnessed["valid"]["results"])

    def test_independent_targets_for_shared_phases(self):
        areas = questions("areas")
        self.assertIn("旅立ちエリア", areas["target"]["area"])
        self.assertRegex(areas["target"]["scroll"].lower(), "viewport|list|scroll")
        battle = questions("battle")
        for key in ("valid", "target"):
            self.assertIn("card", battle[key]["play"].lower())
            self.assertNotIn("次へ", battle[key]["play"])
            self.assertIn("次へ", battle[key]["results"])
        self.assertIn("入手カード", battle["criteria"]["results"])

    def test_questions_are_isolated(self):
        packet = questions("areas")
        for key in ("criteria", "valid", "target"):
            packet[key]["depart"] = "changed"
            self.assertNotIn("depart", questions("areas")[key])
