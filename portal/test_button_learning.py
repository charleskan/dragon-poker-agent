"""A missing annotation should not prevent learning a visible private control."""
from dataclasses import replace
from unittest.mock import patch

import cv2 as cv
import numpy as np
from django.test import TestCase

from drapo.vision_agent import RecoveryDecision
from .models import Knowledge
from .targets import infer_button
from . import test_semantic_memory as fixture
from .test_semantic_memory import read


def button(text, y=360):
    image = np.zeros((1200, 540, 3), np.uint8)
    cv.rectangle(image, (50, y-40), (490, y+40), (200,) * 3, -1)
    cv.putText(image, text, (120, y+15), 0, 1.2, (10,) * 3, 3)
    return image


class ButtonLearning(TestCase):
    route = fixture.SemanticMemory.route

    def setUp(self):
        fixture.SemanticMemory.setUp(self)
        self.tap = RecoveryDecision("tap", None, None, None, points=(500, 300), shared=True)

    def test_only_success_teaches_private_relocatable_control(self):
        route = self.route("A")
        image = button("Continue")
        with patch("drapo.vision_agent.recover", return_value=self.tap):
            route.menu_session.acknowledge(read(route, image))
        route.memory.flush()
        self.assertFalse(Knowledge.objects.exists())
        route.menu_session.observed("battle")
        route.memory.flush()
        edge = Knowledge.objects.get()
        self.assertTrue(edge.template)
        self.assertFalse(edge.transition.scope.startswith("g:"))
        moved = button("Continue", 600)
        with patch("drapo.vision_agent.recover") as model:
            self.assertEqual(read(self.route("A"), moved).points, (500, 500))
            model.assert_not_called()
            read(self.route("A", tenant=self.b), moved)
            read(self.route("A", sp=3), moved)
            read(self.route("B"), moved)
            read(self.route("A"), np.maximum(image, moved))
            read(self.route("A"), button("Other"))
            self.assertEqual(model.call_count, 5)

    def test_supplied_box_missing_tap_recovers_only_in_private_scope(self):
        route = self.route("A")
        tap = replace(self.tap, target="Continue", target_box=(100, 200, 350, 400))
        with patch("drapo.vision_agent.recover", return_value=tap):
            route.menu_session.acknowledge(read(route, button("Continue")))
        route.menu_session.observed("battle")
        route.memory.flush()
        edge = Knowledge.objects.get()
        self.assertTrue(edge.template)
        self.assertFalse(edge.transition.scope.startswith("g:"))
        with patch("drapo.vision_agent.recover") as model:
            moved = button("Continue", 600)
            self.assertEqual(read(self.route("A"), moved).points, (500, 500))
            model.assert_not_called()
            read(self.route("A", tenant=self.b), moved)
            model.assert_called_once()

    def test_visible_tap_can_learn_a_box_overlapping_masked_footer(self):
        from .targets import describe, locate
        image = button("Menu", 1140)
        tap = replace(self.tap, target="Menu", points=(500, 950), target_box=(100, 920, 900, 1000))
        info = describe(tap, image)
        self.assertEqual(locate(image[:, :, 0], info), tap.points)
        self.assertNotIn("template", describe(replace(tap, points=(500, 990)), image))

    def test_usable_box_does_not_invoke_recovery(self):
        route = self.route("A")
        tap = replace(self.tap, target="Continue", target_box=(100, 270, 900, 330))
        with patch("drapo.vision_agent.recover", return_value=tap), patch("portal.targets.infer_button") as infer:
            route.menu_session.acknowledge(read(route, button("Continue")))
            infer.assert_not_called()
        route.menu_session.observed("battle")
        route.memory.flush()
        self.assertTrue(Knowledge.objects.get().transition.scope.startswith("g:"))

    def test_no_guesses_without_button_boundary_or_for_task_parameters(self):
        image = button("Room 6")
        for target in ("$event", "$difficulty", "$deck", "$sp"):
            tap = replace(self.tap, target=target)
            self.assertIs(infer_button(tap, image), tap)
        repeated = np.maximum(image, button("Room 6", 600))
        self.assertIs(infer_button(self.tap, repeated), self.tap)
        self.assertIs(infer_button(self.tap, np.zeros_like(image)), self.tap)
        hud = replace(self.tap, points=(500, 40))
        self.assertIs(infer_button(hud, button("Top", 50)), hud)
