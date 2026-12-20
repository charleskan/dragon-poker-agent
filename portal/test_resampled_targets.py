"""Menu controls can arrive from streams with different native resolutions."""
import cv2 as cv
import numpy as np
from django.test import SimpleTestCase

from drapo.vision_agent import RecoveryDecision
from .targets import describe, match_target


def frame(text, y=300):
    image = np.full((1200, 540, 3), 40, np.uint8)
    cv.putText(image, text, (128, y + 52), 0, 1.2, (250,) * 3, 3, cv.LINE_AA)
    return image


def resample(image):
    small = cv.resize(image, (360, 800), interpolation=cv.INTER_AREA)
    return cv.resize(small, (540, 1200), interpolation=cv.INTER_AREA)


class ResampledTargets(SimpleTestCase):
    def setUp(self):
        tap = RecoveryDecision("tap", None, None, None, points=(500, 290),
                               target_box=(200, 250, 800, 325), target="Continue")
        self.info = describe(tap, frame("Continue"))

    def test_relocated_control_after_resampling(self):
        screen = resample(frame("Continue", 600))
        self.assertEqual(match_target(screen[:, :, 0], self.info)[0], (500, 540))
        for label in ("$event", "$difficulty", "$deck", "$sp", ""):
            self.assertIsNone(match_target(screen[:, :, 0], dict(self.info, target=label))[0])

    def test_similar_named_controls_still_distinguish_digits(self):
        tap = RecoveryDecision("tap", None, None, None, points=(500, 290),
                               target_box=(200, 250, 800, 325), target="Room 6")
        info = describe(tap, frame("Room 6"))
        self.assertIsNone(match_target(resample(frame("Room 8"))[:, :, 0], info)[0])

    def test_changed_or_repeated_label_is_not_a_unique_target(self):
        screen = resample(frame("Continua"))
        self.assertIsNone(match_target(screen[:, :, 0], self.info)[0])
        duplicate = np.maximum(frame("Continue"), resample(frame("Continue", 600)))
        self.assertEqual(match_target(duplicate[:, :, 0], self.info), (None, "ambiguous"))
