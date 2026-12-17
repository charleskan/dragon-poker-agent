"""STP checks on the 4.14.0 gauge, using synthetic digits only."""
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from .test_vmos_hud import draw
from .vmos_hud import read_stats
from .vmos_panels import fraction


def glossy_bar(text):
    frame = np.zeros((1200, 540, 3), np.uint8)
    draw(frame, text, 266, 83)
    strip = frame[82:97, 182:294]
    background = np.linspace(172, 45, 15)[:, None, None]
    strip[:] = background + (195 - background) * (strip / 255)
    return frame


class StageBalanceTests(TestCase):
    @patch("portal.vmos_panels.subprocess.run", side_effect=AssertionError("unexpected OCR"))
    def test_stage_reads_full_partial_and_insufficient_balances_locally(self, _):
        for balance in ((855, 855), (847, 855), (106, 320), (8, 80), (0, 45)):
            with self.subTest(balance=balance):
                frame = glossy_bar("%d/%d" % balance)
                self.assertEqual(fraction(frame), balance)

    @patch("portal.vmos_panels.subprocess.run", side_effect=AssertionError("unexpected OCR"))
    def test_stage_requires_three_matches_even_when_the_home_display_has_two(self, _):
        frame = glossy_bar("855/855")
        two = ["855/855"] * 2
        with patch("portal.vmos_hud.left_stp_rows", return_value=two):
            self.assertEqual(read_stats(frame), {"stp": 855, "capacity": 855})
        with patch("portal.vmos_panels.left_stp_rows", return_value=two):
            self.assertIsNone(fraction(frame))
        with patch("portal.vmos_panels.left_stp_rows", return_value=["855/855"] * 3 + ["847/855"]):
            self.assertIsNone(fraction(frame))

    @patch("portal.vmos_panels.subprocess.run", side_effect=AssertionError("unexpected OCR"))
    def test_rejects_malformed_or_missing_balances(self, _):
        for raw in ("855855", "855", "/855", "855/", "8/0"):
            with self.subTest(raw=raw):
                self.assertIsNone(fraction(glossy_bar(raw)))
