"""Synthetic V08 menu strips. No game screenshots, OCR binaries or network needed."""
from unittest.mock import patch

from django.test import SimpleTestCase
import numpy as np

from drapo.discovery import entry_point
from drapo.jev import Box
from drapo.registration import title, valid_level
from .test_event_scan import banner, text
from .vmos_panels import feature
from .vmos_tiers import detail_rows, difficulty_rows, open_tiers, read_tier, scroll_region, without_prices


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
            moved = np.roll(self.image, (123, -40), axis=(0, 1))
            self.assertEqual(entry_point(moved, detail_rows(moved), name), (230, 623))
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

    def test_scrolled_headings_and_prices_move_without_a_fixed_pitch(self):
        self.tier(246)
        self.tier(394)
        self.tier(895)
        shifted = np.roll(self.image, -124, axis=1)
        self.ocr.side_effect = [
            ("星祭り【超神級】", .90), ("STP最大12消費全3戦", .91), ("12", .96),
            ("星祭り【竜級】", .90), ("STP最大38消費全3戦", .91), ("38", .96),
            ("星祭り【星王級】", .90), ("STP最大60消費全3戦", .91), ("60", .96),
        ]
        rows = difficulty_rows(shifted, [text("星祭り【竜級】", 150, 394)])
        self.assertEqual([r["y"] for r in rows], [246, 295, 394, 443, 895, 944])
        self.assertEqual(rows[3]["digits"][0], 358-124)
        event = dict(title="星祭り", until="2030-12-30T00:00:00+00:00")
        tiers = open_tiers(rows, event)
        self.assertEqual([(t["level"], t["cost"]) for t in tiers], [("超神級", 12), ("竜級", 38), ("星王級", 60)])
        self.assertEqual(open_tiers(rows, dict(event, title="別の祭り")), [])

    def test_ambiguous_band_or_other_rows_never_price_the_target(self):
        self.tier(399)
        self.assertIsNone(read_tier(self.image, text("星祭り【上級】", 274, 284)))
        self.image[430:441, 280:460] = 240
        self.assertIsNone(read_tier(self.image, text("星祭り【初級】", 274, 399)))
        self.ocr.assert_not_called()
        first = text("星祭り【初級】", 274, 284)
        second = text("星祭り【上級】", 274, 310)
        price = text("STP最大12消費全3戦", 280, 342)
        item = dict(title="星祭り", until="2030-12-30T00:00:00+00:00")
        for rows in ([first, second, price], [first, price, price], [first, first, price],
                     [first, dict(price, x=70)], [first, dict(price, y=446)]):
            self.assertEqual(open_tiers(rows, item), [])
        self.assertEqual(without_prices([first, price]), [first])

    def test_new_level_names_have_a_bounded_japanese_form(self):
        self.assertTrue(valid_level("星王級"))
        for label in ("級", "初", "上級123", "危"*12+"級", "STR級", "初級\n", None):
            self.assertFalse(valid_level(label))

    def test_scroll_must_cross_the_recognized_list_inside_the_viewport(self):
        rows = [text("星祭り【星王級】", 274, 449, 212)]
        self.assertTrue(scroll_region("difficulty", rows, Box(.5, .20, .95, .87, .95)))
        self.assertFalse(scroll_region("difficulty", rows, Box(.03, .20, .42, .87, .95)))
        self.assertTrue(scroll_region("event_list", banner("星祭り"), Box(.10, .16, .90, .85, .98)))
        self.assertFalse(scroll_region("event_list", banner("星祭り"), Box(.10, .55, .90, 1, .98)))
        self.assertFalse(scroll_region("event_list", rows, Box(.10, .16, .90, .85, .98)))
