from dataclasses import replace
from types import SimpleNamespace

import numpy as np
from django.test import SimpleTestCase

from drapo.quests import Quest
from drapo.vision_agent import RecoveryDecision
from .jev_menu import menu_image
from .menu_session import Step
from .targets import describe
from .test_targets import menu
from .tier_prefix import capture_prefix, match_return, prefix_length, prefix_target
from .visual_memory import menu_vector


class PrefixRevisitTests(SimpleTestCase):
    def setUp(self):
        self.shared = "event_run:shared-v1"
        self.memory = SimpleNamespace(quest=Quest("key", "event", "活動", 2, vmos_event=True))
        self.pages = [menu([f"{name} {i}" for i in range(9)]) for name in ("Adventure", "Category", "Event")]

    def tap(self, seq, label, image):
        safe = menu_image(image)
        action = RecoveryDecision("tap", None, None, None, points=(730, 495),
                                  target_box=(40, 460, 960, 535), target=label)
        return Step(self.shared, "tap", menu_vector(safe), origin="model", tap_ack=(seq, describe(action, safe)))

    def capture(self, *steps):
        tier = Step("loadout", "tap", b"tiers", selection=(("$difficulty",), dict(seq=9, x=335, y=287)))
        return capture_prefix([(step, after.vector) for step, after in zip(steps, (*steps[1:], tier))]
                              + [(tier, None)], self.memory, self.shared)

    def test_only_the_original_menu_and_unique_control_can_be_revisited(self):
        first = self.tap(7, "みんなと冒険開始！", self.pages[0])
        event = self.tap(8, "$event", self.pages[2])
        prefix = self.capture(first, event)
        self.assertEqual(prefix_length(prefix), 2)
        event.tap_ack[1]["offset"][0] = 0
        self.assertEqual(prefix_target(prefix, 0, self.pages[0]), (394, 594))
        self.assertEqual(prefix_target(prefix, 1, self.pages[2]), (394, 594))
        duplicate = self.pages[2].copy()
        duplicate[660:750] = duplicate[552:642]
        changed = np.zeros_like(duplicate)
        changed[552:642] = self.pages[2][552:642]
        for page in (None, self.pages[0], duplicate, changed, changed[:600], changed.astype(float)):
            self.assertIsNone(prefix_target(prefix, 1, page))
        for index in (-1, True, 2):
            self.assertIsNone(prefix_target(prefix, index, self.pages[2]))

    def test_switch_requires_an_acknowledged_public_category(self):
        first = self.tap(6, "みんなと冒険開始！", self.pages[0])
        event = self.tap(8, "$event", self.pages[2])
        for label in ("→", "スペシャル"):
            switch = self.tap(7, label, self.pages[1])
            prefix = self.capture(first, switch, event)
            self.assertEqual(prefix_length(prefix), 3)
            for index, page in enumerate(self.pages):
                self.assertEqual(prefix_target(prefix, index, page), (394, 594))
            self.assertIsNone(prefix_target(prefix, 3, self.pages[2]))
        for label in ("購入", "出発する", "不明", "スペシャル購入", "$difficulty", "$deck"):
            prefix = self.capture(first, self.tap(7, label, self.pages[1]), event)
            self.assertEqual(prefix_length(prefix), 0)
            self.assertIsNone(prefix_target(prefix, 0, self.pages[0]))
            if not label.startswith("$"):
                self.assertEqual(match_return(prefix, self.pages[0]), "matched_switch")
        for invalid in (replace(switch, source="loadout"), replace(switch, tap_ack=None),
                        replace(switch, detour=True), replace(switch, tap_ack=(6, switch.tap_ack[1]))):
            self.assertEqual(prefix_length(self.capture(first, invalid, event)), 0)

    def test_no_path_for_unknown_origin_missing_event_or_bad_offset(self):
        first = self.tap(7, "みんなと冒険開始！", self.pages[0])
        event = self.tap(8, "$event", self.pages[2])
        for invalid in (None, self.capture(first), self.capture(first, replace(event, origin=None)),
                        self.capture(first, self.tap(8, "出発する", self.pages[2])),
                        self.capture(first, replace(event, tap_ack=(8, dict(event.tap_ack[1], offset=[1, .5]))))):
            self.assertEqual(prefix_length(invalid), 0)
            self.assertIsNone(prefix_target(invalid, 0, self.pages[0]))
