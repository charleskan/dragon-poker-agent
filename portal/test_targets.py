"""Local label matching under synthetic list reorder, changed digits and lighting."""
import cv2 as cv
import numpy as np
from django.test import SimpleTestCase

from drapo.vision_agent import RecoveryDecision
from .targets import describe, locate
from .visual_memory import menu_vector, similar


def menu(labels):
    image = np.full((1200, 540, 3), 40, np.uint8)
    for i, label in enumerate(labels):
        y = 120+i*108
        cv.rectangle(image, (16, y), (524, y+90), (160,)*3, -1)
        cv.rectangle(image, (32, y+10), (102, y+80), (50,)*3, -1)
        cv.circle(image, (67, y+45), 22, (230,)*3, 3)
        cv.putText(image, label, (119, y+55), 0, .78, (20,)*3, 2, cv.LINE_AA)
        cv.putText(image, 'STP 30', (408, y+55), 0, .65, (20,)*3, 2, cv.LINE_AA)
    return image


class TargetTest(SimpleTestCase):
    def setUp(self):
        self.labels = [f"Stage {i}" for i in range(9)]
        self.tap = RecoveryDecision("tap", None, None, None, points=(730, 495),
                                    target_box=(40, 460, 960, 535), target="$event")

    def test_label_overrides_nearly_identical_buttons(self):
        for label, other in (("Stage 4", "Stage 9"), ("Level 3", "Level 8"), ("Deck 6", "Deck 8"), ("SP 1", "SP 7")):
            with self.subTest(label=label):
                self.labels[4:6] = [label, other]
                before = menu(self.labels)
                info = describe(self.tap, before)
                self.labels[4:6] = [other, label]
                after = menu(self.labels)
                self.assertTrue(similar(menu_vector(before), menu_vector(after)))
                self.assertEqual(locate(after[:, :, 0], info), (730, 585))
                for replacement in (other, label):
                    self.labels[4:6] = [replacement]*2
                    self.assertIsNone(locate(menu(self.labels)[:, :, 0], info))

    def test_background_drift_outside_and_inside_target(self):
        before = menu(self.labels)
        info = describe(self.tap, before)
        gray = before[:, :, 0].copy()
        gray[120:300] = 0
        gray[552:642] += np.linspace(0, 20, 540, dtype=np.uint8)
        self.assertEqual(locate(gray, info), self.tap.points)

    def test_private_hud_or_whole_frame_cannot_be_a_target(self):
        for box in ((0, 0, 1000, 1000), (0, 80, 1000, 980), (300, 300, 500, 400)):
            tap = RecoveryDecision("tap", None, None, None, points=(730, 495), target_box=box)
            self.assertNotIn("template", describe(tap, menu(self.labels)))
