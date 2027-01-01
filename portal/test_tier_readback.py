from unittest.mock import patch

import numpy as np
from django.test import SimpleTestCase

from .test_tier_counts import paint
from .tier_rule import TIER_ISSUES, read_selected_counter, tier_readable, tier_readback, tier_retrospective, tier_review


class TierReadbackTests(SimpleTestCase):
    anchors = (308, 423, 538)
    point = (335, 287)

    def setUp(self):
        self.badges = self.enterContext(patch("portal.tier_rule.badge_rows", return_value=[]))
        self.ocr = self.enterContext(patch("drapo.linux_ocr.read", return_value=[]))
        self.digits = self.enterContext(patch("portal.tier_rule._read_counters"))

    def panel(self, numbers, shift=0):
        image = np.zeros((1200, 540, 3), np.uint8)
        image[198:223, 277:502:4] = 180
        for i, (y, number) in enumerate(zip(self.anchors, numbers)):
            y += shift
            image[y-30:y-14, 275:500:3+i] = 185
            image[y-8:y+8, 277:450:4+i] = 210
            image[y+16:y+31, 275:393:3+i] = 240
            band = paint(image, y+56)
            if number:
                band[:, 366:375] = 0
                band[:3, 366:375] = (0, 230, 255)
                band[:, 371:375] = (0, 230, 255)
                if number == 2:
                    band[-3:, 366:375] = (0, 230, 255)
        return image

    def line(self, y, text):
        return dict(x=50, y=round((y-185)*1200/913), w=245, h=17, text=text)

    def frames(self, a=(0, 0, 0), b=(1, 0, 0), c=(1, 0, 0)):
        self.digits.side_effect = [dict(zip(self.anchors, row)) for row in (a, b, c)]
        return self.panel(a), self.panel(b), self.panel(c)

    def test_two_matching_reads_and_a_missing_price_with_the_same_ink(self):
        before, first, second = self.frames()
        self.ocr.side_effect = [[], [self.line(324, "STP15消費")], []]
        self.assertEqual(tier_review(before, self.point, first, second), (True, "advanced"))
        self.assertEqual(self.ocr.call_count, 3)
        self.assertEqual(self.digits.call_count, 3)

    def test_retrospective_checks_both_points_and_does_not_replace_two_live_reads(self):
        before, after, _ = self.frames()
        self.assertEqual(tier_retrospective(before, self.point, after, (346, 286)), "advanced")
        self.assertEqual(self.digits.call_count, 2)
        self.assertEqual(tier_review(before, self.point, after, after), (False, "unreadable"))
        for point, expected in (((335, 416), "conflict"), ((335, 345), "unreadable")):
            with self.subTest(point=point):
                before, after, _ = self.frames()
                self.assertEqual(tier_retrospective(before, self.point, after, point), expected)

    def shifted(self, *samples):
        self.digits.side_effect = [{y+dy: n for y, n in zip(self.anchors, row)} for dy, row in samples]
        return [self.panel(row, dy) for dy, row in samples]

    def test_each_page_uses_its_own_anchors_but_the_same_header(self):
        a, b = (0, 0, 0), (1, 0, 0)
        before, after = self.shifted((0, a), (-3, b))
        details = {}
        self.assertEqual(tier_retrospective(before, self.point, after, self.point, diagnostics=details), "advanced")
        self.assertEqual((self.ocr.call_count, self.digits.call_count), (2, 2))
        self.assertEqual(details["issues"], [])
        self.assertEqual(details["unaligned"], "conflict")
        for field in ("title_badge", "price_ink", "other_ink"):
            self.assertTrue(any(k.startswith(field + "_") for k in details["unaligned_issues"]))
        for dy, expected in ((3, (True, "advanced")), (4, (False, "conflict"))):
            before, first, second = self.shifted((0, a), (2, b), (dy, b))
            self.assertEqual(tier_review(before, self.point, first, second), expected)

    def test_unaligned_match_never_overrides_a_conflict(self):
        before, after = self.panel((0, 0, 0)), self.panel((1, 0, 0))
        self.digits.side_effect = [dict.fromkeys(self.anchors, 0), {y+3: int(i == 0) for i, y in enumerate(self.anchors)}]
        self.badges.side_effect = [[(y+dy, str(i)) for i, y in enumerate(self.anchors)] for dy in (0, 3)]
        details = {}
        self.assertEqual(tier_retrospective(before, self.point, after, self.point, diagnostics=details), "conflict")
        self.assertTrue(details["issues"])
        self.assertEqual((details["unaligned"], details["unaligned_issues"]), ("advanced", []))

    def test_aligned_rows_still_reject_skipped_counts_and_changed_unreadable_neighbors(self):
        for target, neighbor, expected in ((2, 0, "conflict"), (1, 0, "advanced"), (1, 2, "unreadable")):
            before, after = self.panel((0, 0, 0)), self.panel((target, neighbor, 0), 2)
            self.digits.side_effect = [dict.fromkeys(self.anchors, 0), {310: target, 425: None, 540: 0}]
            details = {}
            self.assertEqual(tier_retrospective(before, self.point, after, self.point, diagnostics=details), expected)
            self.assertEqual("target_delta" in details["issues"], target == 2)
            self.assertEqual(any(k.startswith("other_ink_") for k in details["issues"]), neighbor != 0)

    def test_retrospective_collects_all_bound_failures_without_text_or_duplicates(self):
        before, after, _ = self.frames(b=(2, 1, 1))
        after[198:223, 277:402] = 0
        after[278:294, 275:392] = 0
        after[324:339, 275:340] = 0
        self.ocr.side_effect = [[self.line(324, "STP15消費"), self.line(439, "STP15消費"), self.line(439, "STP15消費")],
                                [self.line(324, "STP36消費"), self.line(390, "クリア回数2回")]]
        details = {}
        self.assertEqual(tier_retrospective(before, self.point, after, self.point, diagnostics=details), "conflict")
        issues = details["issues"]
        self.assertEqual(issues, sorted(set(issues) & set(TIER_ISSUES)))
        self.assertTrue({"price_ocr", "price_value", "count_ocr", "target_delta", "other_value",
                         "header_correlation", "title_badge_correlation", "price_ink_correlation"} <= set(issues))
        self.assertTrue(any(k.startswith("other_ink_") for k in issues))
        self.assertEqual(details, dict(issues=issues, unaligned="conflict", unaligned_issues=issues))

    def test_stroke_failure_and_unreadable_geometry_are_distinct(self):
        before, after, _ = self.frames()
        details = {}
        with patch("portal.targets._same_strokes", side_effect=lambda image, *_: image.shape != (60, 279)):
            self.assertEqual(tier_retrospective(before, self.point, after, self.point, diagnostics=details), "conflict")
        self.assertEqual(details["issues"], ["header_strokes"])
        self.assertEqual(tier_retrospective(before, self.point, None, self.point, diagnostics=details), "unreadable")
        self.assertEqual(details, dict(issues=["geometry"], unaligned="unreadable", unaligned_issues=["geometry"]))

    def test_only_the_selected_counter_can_advance(self):
        for a, b, c, expected in (
            ((0, 0, 0), (0, 0, 0), (0, 0, 0), "unchanged"),
            ((0, 0, 0), (0, 1, 0), (0, 1, 0), "advanced"),
            ((0, 0, 0), (0, 1, 0), (0, 0, 0), "conflict"),
            ((0, 0, 0), (0, 2, 0), (0, 2, 0), "conflict"),
            ((0, 1, 0), (0, 0, 0), (0, 0, 0), "conflict"),
            ((0, 0, 0), (1, 0, 0), (1, 0, 0), "conflict"),
            ((0, 0, 0), (1, 1, 0), (1, 1, 0), "conflict"),
        ):
            with self.subTest(a=a, b=b, c=c):
                before, first, second = self.frames(a, b, c)
                self.assertEqual(tier_readback(before, (335, 416), first, second), expected)

    def test_rejects_a_changed_header_title_badge_or_price_on_either_observation(self):
        for top, end in ((198, 222), (278, 294), (300, 316), (324, 339), (439, 454)):
            for which in (1, 2):
                with self.subTest(top=top, which=which):
                    images = self.frames()
                    images[which][top:end, 289:340] = 255
                    self.assertEqual(tier_review(images[0], self.point, *images[1:]), (False, "conflict"))
        badges = [(y, str(i)) for i, y in enumerate(self.anchors)]
        self.badges.side_effect = [badges, badges, [(308, "other"), *badges[1:]]]
        before, first, second = self.frames()
        self.assertEqual(tier_review(before, self.point, first, second), (False, "conflict"))

    def test_price_disagreements_or_ambiguous_readings_override_visual_matches(self):
        a, b = self.line(324, "STP15消費"), self.line(324, "STP36消費")
        for lines in (([a], [], [b]), ([], [a], [b]), ([a, b], [], []), ([], [a, a], [])):
            with self.subTest(lines=lines):
                self.ocr.side_effect = lines
                before, first, second = self.frames()
                self.assertEqual(tier_review(before, self.point, first, second), (False, "conflict"))

    def test_count_conflict_keeps_table_identity_but_does_not_claim_success(self):
        before, first, second = self.frames()
        self.ocr.side_effect = [[], [], [self.line(354, "クリア回数2回")]]
        self.assertEqual(tier_review(before, self.point, first, second), (True, "conflict"))
        self.ocr.side_effect = None
        before, first, second = self.frames()
        self.assertEqual(tier_review(before, self.point, before.copy(), before.copy()), (True, "conflict"))

    def test_an_unreadable_neighbor_requires_unchanged_counter_pixels(self):
        for altered in (False, True):
            with self.subTest(altered=altered):
                before, first, second = self.frames(c=(1, None, 0))
                if altered:
                    second = self.panel((1, 2, 0))
                self.assertEqual(tier_review(before, self.point, first, second),
                                 (True, "unreadable" if altered else "advanced"))

    def test_missing_target_or_invalid_geometry_never_counts_as_an_advance(self):
        before, first, second = self.frames(c=(None, 0, 0))
        self.assertEqual(tier_review(before, self.point, first, second), (True, "unreadable"))
        self.digits.side_effect = None
        self.digits.return_value = dict.fromkeys(self.anchors, 0)
        self.assertEqual(read_selected_counter(before, self.point), "readable")
        self.assertTrue(tier_readable(before, self.point))
        for point in ((120, 287), (335, 345), (True, 287), None):
            self.assertFalse(tier_readable(before, point))
        for invalid in (None, first[1:], first.astype(float), np.zeros_like(first)):
            self.assertFalse(tier_readable(invalid, self.point))
            self.assertEqual(tier_review(before, self.point, invalid, second), (False, "unreadable"))
        self.digits.return_value[308] = None
        self.assertFalse(tier_readable(before, self.point))
