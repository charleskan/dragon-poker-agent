"""Preview tests use the packaged rank features and synthetic panels only."""
from unittest import TestCase
from unittest.mock import patch

import cv2 as cv
import numpy as np

from drapo.adb_runtime import SUPPORTED_SIZES
from drapo.vision import HAND_X, Reader
from .preview_image import MAX_PREVIEW_BYTES, encode_preview
from .vmos_panels import BOXES, crop, feature, patterns


def hand():
    # Draw a Drag cue and four distinct rank glyphs in the reader's 640-wide space.
    reader = Reader()
    image = np.zeros((1422, 640, 3), np.uint8)
    y = 989
    image[y-15:y+15, 270:370][reader.marker > 100] = (0, 220, 240)
    for x, template in zip(HAND_X, reader.templates):
        image[y+169:y+201, x-22:x+22] = (template / 1.55 + 90).astype(np.uint8)[:, :, None]
    return cv.resize(image, (540, 1200), interpolation=cv.INTER_AREA)


class PreviewImageTests(TestCase):
    def test_supported_sizes_keep_hand_but_discard_system_bars_notifications_and_hud(self):
        for width, height in SUPPORTED_SIZES:
            with self.subTest(width=width):
                image = cv.resize(hand(), (width, height), interpolation=cv.INTER_NEAREST)
                encoded = encode_preview(image, "battle")
                self.assertIsInstance(encoded, bytes)
                self.assertLessEqual(len(encoded), MAX_PREVIEW_BYTES)
                preview = cv.imdecode(np.frombuffer(encoded, np.uint8), cv.IMREAD_COLOR)
                self.assertEqual(preview.shape, (560, 360, 3))
                self.assertGreater(preview.max(), 180)
                image[:312*height//1200] = 238
                image[1152*height//1200:] = 130
                before = image.copy()
                self.assertEqual(encode_preview(image, "battle"), encoded)
                np.testing.assert_array_equal(image, before)

    def test_require_a_known_turn_or_matching_results_anchors(self):
        image = hand()
        self.assertIsNone(encode_preview(image, "results"))
        image[820:860] = 0
        self.assertIsNone(encode_preview(image, "battle"))
        # Use synthetic fingerprints to exercise all three reward anchors.
        rewards = np.zeros_like(image)
        for region in BOXES["results"]:
            crop(rewards, region)[:] = (0, 90, 220)
        anchors = [feature(crop(rewards, b)) for b in BOXES["results"]]
        with patch("portal.vmos_panels.patterns", return_value={**patterns(), "results": anchors}):
            self.assertTrue(encode_preview(rewards, "results"))
            self.assertIsNone(encode_preview(rewards, "battle"))
            for region in BOXES["results"]:
                covered = rewards.copy()
                crop(covered, region)[:] = 0
                self.assertIsNone(encode_preview(covered, "results"))

    def test_rejects_fields_and_known_login_panels_even_with_hand_visible(self):
        image = hand()
        image[433:469, 120:420] = 255
        self.assertIsNotNone(Reader().read(image))
        self.assertIsNone(encode_preview(image, "battle"))
        image = hand()
        notice = [feature(crop(image, b)) for b in BOXES["notice"]]
        with patch("portal.vmos_panels.patterns", return_value={**patterns(), "notice": notice}):
            self.assertIsNone(encode_preview(image, "battle"))

    def test_invalid_input_unknown_screen_and_other_phases_never_reach_encoder(self):
        image = hand()
        with patch("cv2.imencode") as encode:
            for invalid in (None, b"bytes", image[1:], image[:, :, 0], image[:, :, :2], image.astype(float),
                            np.zeros_like(image)):
                self.assertIsNone(encode_preview(invalid, "battle"))
            for phase in (None, [], "login", "transfer", "home", "menu", "download", "unknown", "clear"):
                self.assertIsNone(encode_preview(image, phase))
            encode.assert_not_called()

    def test_encoding_error_or_oversize_never_returns_original(self):
        huge = np.zeros(MAX_PREVIEW_BYTES + 1, np.uint8)
        with patch("cv2.imencode", return_value=(True, huge)) as encode:
            self.assertIsNone(encode_preview(hand(), "battle"))
            self.assertEqual(encode.call_count, 2)
        with patch("cv2.imencode", side_effect=cv.error("encoder")):
            self.assertIsNone(encode_preview(hand(), "battle"))
