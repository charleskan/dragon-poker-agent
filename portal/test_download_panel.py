"""Exercise download alignment without storing any game screenshot."""
from unittest import TestCase
from unittest.mock import patch

import cv2 as cv
import numpy as np

from .vmos_panels import download_point, download_reference, patterns, seen


def panel():
    image = np.zeros((1200, 540, 3), np.uint8)
    white = (255, 255, 255)
    image[438:461, 208:341] = (15, 20, 155)
    image[624:672, 127:238] = (155, 45, 15)
    image[622:671, 299:402] = (15, 35, 185)
    for word, point in (("DL", (255, 457)), ("Cancel", (150, 654)), ("OK", (339, 654)),
                        ("Get the game files", (152, 505)), ("Download the data", (152, 525)),
                        ("Continue now?", (152, 548))):
        cv.putText(image, word, point, cv.FONT_HERSHEY_SIMPLEX, .55, white, 2)
    return image


class DownloadPanelTests(TestCase):
    def setUp(self):
        self.image = panel()
        self.reference = download_reference(self.image)
        self.enterContext(patch("portal.vmos_panels.patterns", return_value={"download": self.reference}))

    def test_size_row_does_not_affect_alignment_or_confirmation(self):
        for size in ("", "1 MB", "923 MB", "928 MB", "1.75 GB", "100000 KB"):
            image = self.image.copy()
            cv.putText(image, size, (186, 600), cv.FONT_HERSHEY_SIMPLEX, .55, (255, 255, 255), 2)
            self.assertEqual(download_reference(image), self.reference)
            self.assertTrue(seen(image, "download"))
            self.assertEqual(download_point(image), (350, 647))
        self.image[572:611] = 255
        self.assertEqual(download_point(self.image), (350, 647))

    def test_dialog_moves_as_one_and_ok_moves_with_it(self):
        for dx, dy in ((-16, -16), (16, 16), (-4, 8), (8, -4)):
            shifted = np.roll(self.image, (dy, dx), axis=(0, 1))
            self.assertEqual(download_point(shifted), (350 + dx, 647 + dy))
        self.assertIsNone(download_point(np.roll(self.image, 20, axis=1)))

    def test_title_both_controls_and_all_three_lines_are_required(self):
        for y, x in ((451, 257), (650, 156), (650, 343), (499, 156), (519, 156), (540, 156)):
            image = self.image.copy()
            image[y-9:y+9, x-4:x+14] = 0
            with self.subTest(y=y, x=x):
                self.assertFalse(seen(image, "download"))
                self.assertIsNone(download_point(image))

    def test_wrong_button_colour_or_relative_position_is_rejected(self):
        image = self.image.copy()
        image[622:671, 299:402] = image[622:671, 299:402, ::-1]
        self.assertIsNone(download_point(image))
        self.image[622:671] = np.roll(self.image[622:671], 5, axis=1)
        self.assertIsNone(download_point(self.image))

    def test_packaged_calibration_rejects_an_unrelated_dialog(self):
        with patch("portal.vmos_panels.patterns", patterns):
            self.assertIsNone(download_point(self.image))
            self.assertIsNone(download_point(self.image[1:]))
            self.assertIsNone(download_point(np.zeros_like(self.image)))
