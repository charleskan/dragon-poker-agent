"""Synthetic V08 menu strips. No game screenshots, OCR binaries or network needed."""
from unittest.mock import patch

from django.test import SimpleTestCase
import numpy as np

from drapo.discovery import entry_point
from drapo.registration import title
from .vmos_panels import feature
from .vmos_tiers import detail_rows, difficulty_rows


class V08Tiers(SimpleTestCase):
    def setUp(self):
        self.image = np.zeros((1200, 540, 3), np.uint8)
        self.ocr = self.enterContext(patch("portal.vmos_tiers.single_line"))

    def test_only_the_public_button_is_fixed(self):
        button = self.image[475:525, 89:451]
        button[:, :, 2] = 185
        button[:, ::3] = 255
        self.enterContext(patch("portal.vmos_tiers._COLLAB", feature(button)))
        self.assertFalse(detail_rows(self.image))
        self.ocr.assert_not_called()
        self.image[216:232, 270:405:2, 2] = 230
        for name in ("魔法祭", "冒険の島"):
            self.ocr.return_value = name, .92
            rows = detail_rows(self.image)
            self.assertEqual(entry_point(self.image, rows, name), (270, 500))
        self.ocr.return_value = "魔法祭", .42
        self.assertFalse(detail_rows(self.image))
        self.ocr.reset_mock()
        button[:] = 0
        self.assertFalse(detail_rows(self.image))
        self.ocr.assert_not_called()

    def tier(self, y):
        self.image[y:y+15, 277:435:2] = 245
        self.image[y+49:y+64, 282:470:2] = 245
        self.image[y+49:y+64, 358:380] = (15, 20, 235)

    def test_visible_titles_and_agreeing_costs_use_actual_screen_coordinates(self):
        self.tier(284)
        self.tier(399)
        self.ocr.side_effect = [
            ("冒険の島【初級]", .87), ("STP最大12消費全3戦", .86), ("12", .95),
            ("冒険の島【上級】", .82), ("STP最大45消費全3戦", .89), ("45", .96),
        ]
        first, cost, second, other = difficulty_rows(self.image)
        self.assertEqual([title(first), title(second)], [("冒険の島", "初級"), ("冒険の島", "上級")])
        self.assertEqual([r["y"] for r in (first, cost, second, other)], [284, 333, 399, 448])
        self.assertEqual((cost["text"], other["text"]), ("STP最大12消費全3戦", "STP最大45消費全3戦"))
        self.assertEqual(self.ocr.call_count, 6)
        digits = self.ocr.call_args.args[0]
        self.assertLess(digits[digits.shape[0]//2, digits.shape[1]//2], 45)

    def test_ambiguous_or_incomplete_cost_never_prices_a_tier(self):
        self.tier(284)
        cost = ("STP最大45消費全3戦", .87)
        for line, number in ((None, None), (("STP最大45消費", .91), None),
                             (("STP最大45消費全2戦", .91), None), ((cost[0], .40), None),
                             (cost, None), (cost, ("46", .89)), (cost, ("45", .60))):
            with self.subTest(line=line, number=number):
                self.ocr.side_effect = [("魔法祭【初級】", .94), line, number]
                heading, = difficulty_rows(self.image)
                self.assertEqual(title(heading), ("魔法祭", "初級"))

    def test_dimmed_titles_and_missing_price_bands_skip_ocr(self):
        self.image[284:300, 277:435] = 135
        self.image[333:349, 282:470] = 255
        self.assertFalse(difficulty_rows(self.image))
        self.ocr.assert_not_called()
        self.image[399:415, 277:435:2] = 240
        self.ocr.return_value = "魔法祭【上級】", .92
        heading, = difficulty_rows(self.image)
        self.assertEqual(title(heading), ("魔法祭", "上級"))
        self.ocr.assert_called_once()
