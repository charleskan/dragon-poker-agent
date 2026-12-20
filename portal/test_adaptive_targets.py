"""Verified observations teach target appearance without erasing distinguishing text."""
import numpy as np
from django.test import TestCase

from drapo.vision_agent import RecoveryDecision
from .models import Tenant
from .targets import describe, match_target, variation
from .test_targets import menu
from .visual_memory import Memory


class AdaptiveTargets(TestCase):
    tap = RecoveryDecision("tap", None, None, None, points=(730, 495),
                           target_box=(40, 460, 960, 535), target="$event")
    goal = "loadout:3:2:goal-v2"

    def frame(self, glow, row=4, label="Stage 4"):
        labels = [f"Stage {i}" for i in range(9)]
        labels[4], labels[row] = labels[row], label
        image = menu(labels)
        y = 120+row*108
        image[y:y+90, 250:390] += (glow*np.sin(np.linspace(0, np.pi, 140))).astype(np.uint8)[:, None]
        return image

    def test_adaptive_match_moves_with_the_label_and_preserves_digits(self):
        info = describe(self.tap, self.frame(0))
        sample = self.frame(30)[:, :, 0]
        points, _ = match_target(sample, info)
        moved = self.frame(75, 6)[:, :, 0]
        self.assertEqual(match_target(moved, info), (None, "target_missing"))
        info["variation"] = variation(sample, info, points)
        self.assertEqual(match_target(moved, info), ((730, 675), "adaptive"))
        self.assertIsNone(match_target(self.frame(75, 6, "Stage 9")[:, :, 0], info)[0])
        moved[552:642] = self.frame(0)[552:642, :, 0]
        self.assertEqual(match_target(moved, info), (None, "ambiguous"))

    def test_only_verified_replay_updates_memory_across_jobs(self):
        tenant = Tenant.objects.create(name="A", signature=b"A", provider="vmos",
                                       handover={"vmos": {"installed_code": 42}})
        memory = Memory(tenant, {})
        frame = self.frame(0)
        key = memory.learn(self.goal, frame, "tap", "battle", points=self.tap.points,
                           edge=dict(describe(self.tap, frame), object="list", duration_ms=500))
        memory.flush()
        memory = Memory(tenant, {})
        sample = self.frame(30)
        value = variation(sample[:, :, 0], memory.edges[key], self.tap.points)
        self.assertFalse(memory.edges[key]["variation"])
        memory.learn(self.goal, sample, "tap", "battle", replay=key, edge=dict(variation=value))
        memory.flush()
        memory = Memory(tenant, {})
        self.assertEqual(memory.edges[key]["variation"], value)
        moved = self.frame(75, 6)
        step = memory.recommend(self.goal, moved, screen=moved)
        self.assertEqual(step[3], (730, 675))
        memory.hint(step, None)
        self.assertEqual(memory.counts["adaptive_hits"], 1)

    def test_two_confirmed_demonstrations_teach_variation_without_a_replay(self):
        tenant = Tenant.objects.create(name="A", signature=b"A", provider="vmos",
                                       handover={"vmos": {"installed_code": 42}})
        memory = Memory(tenant, {})
        for glow in (30, 0):
            frame = self.frame(glow)
            info = dict(describe(self.tap, frame), subject="catalogue", object="list", duration_ms=500)
            key = memory.learn(self.goal, frame, "tap", "battle", points=self.tap.points, edge=info)
            memory.flush()
            memory.refresh()
        self.assertTrue(memory.edges[key].get("variation"))
        self.assertEqual(match_target(self.frame(75, 6)[:, :, 0], memory.edges[key]), ((730, 675), "adaptive"))
        self.assertIsNone(match_target(self.frame(75, 6, "Stage 9")[:, :, 0], memory.edges[key])[0])

    def test_other_digits_are_not_training_evidence(self):
        from .targets import demonstrated_variation

        original = describe(self.tap, self.frame(0))
        for label in ("Stage 9", "Stage 1", "Stage 8"):
            self.assertIsNone(demonstrated_variation(original, describe(self.tap, self.frame(30, label=label))))
