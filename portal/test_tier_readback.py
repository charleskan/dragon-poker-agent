from types import SimpleNamespace
from unittest.mock import patch

import cv2 as cv
import numpy as np
from django.test import SimpleTestCase

from .cloud_vision import event_key, event_quests
from .test_tier_counts import paint
from .tier_rule import (TIER_ISSUES, _assign_tier_values, inspect_tier_counts, inspect_tier_identity,
                        read_selected_counter, tier_readable, tier_readback, tier_retrospective, tier_review)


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

    def identity_scope(self):
        events = {}
        for i, (level, cost) in enumerate((("甲【初級】", 15), ("乙【初級】", 15), ("甲【中級】", 36))):
            data = dict(jp="祭", level=level, row=i, cost=cost, until=None)
            events[event_key(data, vmos=True)] = data
        activity = dict(build="4", complete=True, keys=list(events), events=events)
        tenant = SimpleNamespace(activities=activity, provider="vmos", signature=b"role",
                                 handover=dict(vmos=dict(installed_code=4)))
        self.owner = self.enterContext(patch("portal.vmos_route.V08Identity")).return_value
        self.owner.owns.return_value = True
        return tenant, next(event_quests(activity, vmos=True))

    def test_tier_identity_requires_the_whole_unique_label_and_vetoes_price_conflicts(self):
        tenant, quest = self.identity_scope()
        image = self.panel((0, 0, 0))
        name = dict(text=quest.difficulty, x=40, y=90, w=220, h=260)
        price = dict(text="ＳＴＰ１５消費", x=42, y=836, w=180, h=210)
        wrong = dict(price, text="STP最大36消費")
        details = dict(tier_identity_reason="old")
        for lines, expected, reason in (
                ([name], "matched", None), ([name, price], "matched", None), ([name, wrong], "mismatch", "price"),
                ([name, price, wrong], "mismatch", "price"), ([dict(name, text="乙【初級】"), price], "mismatch", "other_tier"),
                ([dict(name, text="甲"), price], "unreadable", "no_exact"),
                ([dict(name, text="【初級】"), price], "unreadable", "no_exact"),
                ([price], "unreadable", "empty"), ([name, name], "ambiguous", "titles_many_exact"),
                ([name, dict(name, text="乙【初級】")], "ambiguous", "titles_many_exact"),
                ([name, dict(name, text="甲")], "ambiguous", "titles_one_exact"),
                ([dict(name, text="乙【初級】"), dict(name, text="甲")], "ambiguous", "titles_one_exact"),
                ([name, price, price], "ambiguous", "duplicate_prices"),
                ([dict(name, y=800)], "unreadable", "title_bounds"), ([dict(name, x=0)], "unreadable", "title_bounds"),
                ([dict(name, y=540)], "matched", None), ([dict(name, x=-1)], "unreadable", "box"),
                ([dict(name, h=True)], "unreadable", "ocr")):
            with self.subTest(lines=lines):
                self.ocr.reset_mock()
                self.ocr.return_value = lines
                self.assertEqual(inspect_tier_identity(tenant, quest, image, self.point, diagnostics=details), expected)
                self.assertEqual(details, dict(tier_identity_reason=reason) if reason else {})
                self.ocr.assert_called_once()
        self.digits.assert_not_called()

    def test_tier_identity_only_ocr_reads_the_selected_row_and_rejects_duplicate_catalogue_names(self):
        tenant, quest = self.identity_scope()
        image = self.panel((0, 0, 0))
        self.ocr.return_value = [dict(text=quest.difficulty, x=40, y=90, w=220, h=260)]
        self.assertEqual(inspect_tier_identity(tenant, quest, image, (335, 416)), "matched")
        self.ocr.assert_called_once()
        crop = cv.imdecode(np.frombuffer(self.ocr.call_args.args[0], np.uint8), cv.IMREAD_COLOR)
        padded = np.pad(image[381:459, 252:], ((4, 4), (4, 4), (0, 0)), constant_values=255)
        expected = cv.resize(padded, None, fx=4, fy=4, interpolation=cv.INTER_CUBIC)
        np.testing.assert_array_equal(crop, expected)
        data = dict(jp="別", level="甲 【初級】", row=0, cost=36, until=None)
        key = event_key(data, vmos=True)
        tenant.activities["events"][key] = data
        tenant.activities["keys"].append(key)
        details = {}
        self.assertEqual(inspect_tier_identity(tenant, quest, image, self.point, diagnostics=details), "ambiguous")
        self.assertEqual(details, dict(tier_identity_reason="duplicate_catalogue"))
        self.ocr.return_value.append(dict(self.ocr.return_value[0], text="甲"))
        self.assertEqual(inspect_tier_identity(tenant, quest, image, self.point, diagnostics=details), "ambiguous")
        self.assertEqual(details, dict(tier_identity_reason="titles_many_exact"))

    def test_tier_identity_joins_only_adjacent_fragments_of_one_complete_title(self):
        tenant, quest = self.identity_scope()
        image = self.panel((0, 0, 0))
        branch = dict(text="甲", x=40, y=170, w=60, h=230)
        suffix = dict(branch, text="【初級】", x=106, w=160)
        price = dict(text="STP15消費", x=42, y=588, w=180, h=280)
        for pieces, status in (
                ([suffix, branch], "matched"),
                ([suffix, dict(branch, text="乙")], "mismatch"),
                ([suffix, dict(branch, x=7)], "unreadable"),
                ([suffix, dict(branch, w=67)], "ambiguous"),
                ([suffix, dict(branch, y=410)], "ambiguous"),
                ([suffix, dict(branch, h=110)], "ambiguous"),
                ([suffix, dict(branch, w=36)], "ambiguous"),
                ([dict(suffix, text="初級"), branch], "ambiguous"),
                ([suffix, branch, dict(branch, x=7, text="余白")], "ambiguous")):
            with self.subTest(pieces=pieces):
                self.ocr.reset_mock()
                self.ocr.return_value = [*pieces, price]
                self.assertEqual(inspect_tier_identity(tenant, quest, image, self.point), status)
                self.ocr.assert_called_once()

    def test_tier_identity_price_edge_needs_independent_same_row_agreement(self):
        tenant, quest = self.identity_scope()
        image = self.panel((0, 0, 0))
        name = dict(text=quest.difficulty, x=40, y=170, w=220, h=230)
        edge = dict(text="STP15消費", x=42, y=864, w=180, h=280)
        price = dict(edge, text="ＳＴＰ １５ 消費", y=240, h=240)
        for second, status in (
                ([price], "matched"), ([], "unreadable"), ([price, price], "unreadable"),
                ([dict(price, text="STP 1 5 消費")], "unreadable"),
                ([dict(price, text="STP36消費")], "unreadable"),
                ([dict(price, y=780)], "unreadable"), ([dict(price, x=0)], "unreadable")):
            with self.subTest(second=second):
                self.ocr.reset_mock()
                self.ocr.side_effect = [[name, edge], second]
                self.assertEqual(inspect_tier_identity(tenant, quest, image, self.point), status)
                self.assertEqual(self.ocr.call_count, 2)
                crop = cv.imdecode(np.frombuffer(self.ocr.call_args.args[0], np.uint8), cv.IMREAD_COLOR)
                np.testing.assert_array_equal(crop, image[308:380, 252:])
        self.digits.assert_not_called()

    def test_tier_identity_separates_price_and_bounded_title(self):
        tenant, quest = self.identity_scope()
        image = self.panel((0, 0, 0))
        name = dict(text=quest.difficulty, x=40, y=170, w=220, h=230)
        price = dict(text="STP15消費", x=42, y=588, w=180, h=280)
        edge = dict(name, text="余白", x=7)
        for lines, status, reason in (
                ([edge, price, name], "matched", None),
                ([name, dict(price, text="STP36消費")], "mismatch", "price"),
                ([dict(name, x=7)], "unreadable", "title_bounds"),
                ([dict(name, y=56)], "unreadable", "title_bounds"),
                ([dict(name, h=660)], "unreadable", "title_bounds"),
                ([name, dict(price, y=635, h=450)], "unreadable", "price_bounds"),
                ([name, dict(price, text="STP 1 5消費")], "unreadable", "price_bounds"),
                ([name, dict(price, y=864, text="STP 1 5消費")], "unreadable", "price_bounds"),
                ([dict(name, text="甲"), dict(price, y=864)], "unreadable", "price_bounds"),
                ([name, price, dict(price, y=864)], "unreadable", "price_bounds"),
                ([dict(name, x=7), dict(price, y=864)], "unreadable", "both_bounds"),
                ([dict(name, x=7), dict(price, y=864, text="STP36消費")], "mismatch", "price"),
                ([dict(name, text="甲"), dict(name, text="【初級】", y=410)], "ambiguous", "titles_no_exact")):
            with self.subTest(lines=lines):
                self.ocr.reset_mock()
                self.ocr.return_value = lines
                details = {}
                self.assertEqual(inspect_tier_identity(tenant, quest, image, self.point, diagnostics=details), status)
                self.assertEqual(details, dict(tier_identity_reason=reason) if reason else {})
                self.ocr.assert_called_once()

    def test_tier_identity_crop_never_extends_into_the_previous_row(self):
        tenant, quest = self.identity_scope()
        image = self.panel((0, 0, 0))
        self.badges.return_value = [(318, "a"), (423, "b"), (528, "c")]
        self.ocr.return_value = [dict(text=quest.difficulty, x=40, y=62, w=220, h=230)]
        details = {}
        self.assertEqual(inspect_tier_identity(tenant, quest, image, (335, 416), diagnostics=details), "unreadable")
        self.assertEqual(details, dict(tier_identity_reason="title_bounds"))
        self.ocr.assert_called_once()
        crop = cv.imdecode(np.frombuffer(self.ocr.call_args.args[0], np.uint8), cv.IMREAD_COLOR)
        padded = np.pad(image[390:459, 252:], ((4, 4), (4, 4), (0, 0)), constant_values=255)
        np.testing.assert_array_equal(crop, cv.resize(padded, None, fx=4, fy=4, interpolation=cv.INTER_CUBIC))

    def test_tier_identity_requires_owner_valid_point_and_complete_local_current_catalogue(self):
        tenant, quest = self.identity_scope()
        image = self.panel((0, 0, 0))

        def rejected(reason, point=self.point, target=quest):
            details = {}
            self.assertEqual(inspect_tier_identity(tenant, target, image, point, diagnostics=details), "unreadable")
            self.assertEqual(details, dict(tier_identity_reason=reason))

        for point in (None, (360, True), (272, 287), (335, 345)):
            rejected("point", point)
        self.owner.owns.return_value = False
        rejected("role")
        self.owner.owns.return_value = True
        for change in (dict(complete=False), dict(build="5"), dict(keys=[quest.key]), dict(events={})):
            with patch.dict(tenant.activities, change):
                rejected("catalogue")
        rejected("quest", target=None)
        with patch("portal.tier_rule.count_bands", return_value=[]):
            rejected("anchors")
        self.ocr.assert_not_called()
        self.ocr.side_effect = OSError
        rejected("ocr")
        self.ocr.assert_called_once()

    def test_two_matching_reads_and_a_missing_price_with_the_same_ink(self):
        before, first, second = self.frames()
        self.ocr.side_effect = [[], [self.line(324, "STP15消費")], []]
        self.assertEqual(tier_review(before, self.point, first, second), (True, "advanced"))
        self.assertEqual(self.ocr.call_count, 3)
        self.assertEqual(self.digits.call_count, 3)

    def test_centered_boxes_can_cross_field_edges_without_extra_ocr(self):
        price = self.line(334, "STP15消費")
        zero = self.line(342, "クリア回数0回")
        one = dict(zero, text="クリア回数1回")
        before, first, second = self.frames()
        self.ocr.side_effect = [[price, zero], [price, one], [price, one]]
        self.assertEqual(tier_review(before, self.point, first, second), (True, "advanced"))
        self.assertEqual((self.ocr.call_count, self.digits.call_count), (3, 3))
        self.ocr.side_effect = [[price, zero]]
        self.digits.side_effect = [dict.fromkeys(self.anchors, 0)]
        self.assertEqual(inspect_tier_counts(before, self.point)[0], dict(row=1, stp=15, clears=0, selected=True))

    def test_open_centers_bounded_heights_and_adjacent_rows(self):
        for kind, low, high in (("price", 5, 36), ("count", 36, 72)):
            issues = set()
            valid = [(308+low, 308+high, 0)]
            values = _assign_tier_values(self.anchors, valid, low, high, kind, issues)
            self.assertEqual((values[308], issues), ([0], set()))
            for top, bottom in ((low-5, low+5), (high-5, high+5), (low-1, high), (high+1, high+5)):
                with self.subTest(kind=kind, top=top, bottom=bottom):
                    issues = set()
                    boxes = [(308+top, 308+bottom, 0)]
                    values = _assign_tier_values(self.anchors, boxes, low, high, kind, issues)
                    self.assertFalse(any(values.values()))
                    self.assertEqual(issues, {kind + "_bounds"})
        issues = set()
        self.assertFalse(any(_assign_tier_values(self.anchors, [(367, 389, 0)], 36, 72, "count", issues).values()))
        self.assertEqual(issues, {"count_bounds"})

    def test_complete_clipped_unbound_duplicate_and_contradictory_lines_are_vetoes(self):
        price, count = self.line(334, "STP15消費"), self.line(342, "クリア回数1回")
        for lines, reason in (
                ([dict(price, x=0)], "price_bounds"), ([dict(price, w=490)], "price_bounds"),
                ([dict(count, y=0)], "count_bounds"), ([dict(count, y=1183)], "count_bounds"),
                ([self.line(394, "STP15消費")], "price_bounds"), ([self.line(394, "クリア回数1回")], "count_bounds"),
                ([price, price], "price_duplicate"), ([count, count], "count_duplicate"),
                ([dict(count, text="クリア回数2回")], "count_digits")):
            with self.subTest(reason=reason, lines=lines):
                before, after, _ = self.frames()
                self.ocr.side_effect = [[], lines]
                details = {}
                self.assertEqual(tier_retrospective(before, self.point, after, self.point, diagnostics=details), "conflict")
                self.assertEqual(set(details["issues"]), {reason, reason.split("_")[0] + "_ocr"})

    def test_centered_price_and_count_hints_still_veto_different_values(self):
        for text, top, issue in (("STP36消費", 334, "price_value"), ("クリア回数2回", 457, "other_value")):
            before, after, _ = self.frames(b=(1, None, 0))
            self.ocr.side_effect = [[self.line(334, "STP15消費")], [self.line(top, text)]]
            details = {}
            self.assertEqual(tier_retrospective(before, self.point, after, self.point, diagnostics=details), "conflict")
            self.assertEqual(details["issues"], [issue])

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

    def test_retrospective_locates_all_failed_strokes_on_the_original_whole_row(self):
        before, after, _ = self.frames()
        blur = cv.blur
        masks = [np.full((47, 258), 20, np.int16) for _ in self.anchors]
        masks[0][22, 146] = 21
        masks[0][40, 145] = 77
        masks[1][23, 145] = 21
        masks[2][46, 146] = 25

        def filtered(image, kernel, *args, **kwargs):
            if image.shape == (47, 258) and kernel == (6, 6):
                return masks.pop(0)
            return blur(image, kernel, *args, **kwargs)

        details = {}
        with patch("portal.targets.cv.blur", side_effect=filtered):
            self.assertEqual(tier_retrospective(before, self.point, after, self.point, diagnostics=details), "conflict")
        self.assertFalse(masks)
        self.assertEqual((self.ocr.call_count, self.digits.call_count), (2, 2))
        issues = ["title_badge_neighbor_center", "title_badge_strokes", "title_badge_target_edge", "title_badge_target_top"]
        self.assertEqual(details, dict(issues=issues, unaligned="conflict", unaligned_issues=issues))

    def test_stroke_regions_are_not_read_for_live_or_correlation_failures(self):
        before, after, third = self.frames()
        after[278:281, 301:306] = 255
        with patch("portal.tier_rule._stroke_regions") as regions:
            self.assertEqual(tier_review(before, self.point, after, third), (False, "conflict"))
            before, after, _ = self.frames()
            after[278:294, 275:392] = 0
            details = {}
            self.assertEqual(tier_retrospective(before, self.point, after, self.point, diagnostics=details), "conflict")
            self.assertEqual(details["issues"], ["title_badge_correlation"])
            regions.assert_not_called()

    def test_revisit_accepts_stable_neighbor_center_only_as_a_conflict(self):
        for value in (0, 1):
            for revisit in (False, True):
                with self.subTest(value=value, revisit=revisit):
                    self.ocr.reset_mock()
                    self.digits.reset_mock()
                    before, first, second = self.frames(b=(value, 0, 0), c=(value, 0, 0))
                    for page in (first, second):
                        page[419:422, 461:466] = 255
                    self.assertEqual(tier_review(before, self.point, first, second, revisit=revisit), (revisit, "conflict"))
                    self.assertEqual((self.ocr.call_count, self.digits.call_count), (3, 3))

    def test_revisit_rejects_a_moving_neighbor_or_any_additional_issue(self):
        price = self.line(324, "STP15消費")
        count = self.line(354, "クリア回数1回")
        for case in ("moving", "target", "header", "geometry", "price", "duplicate", "count", "delta", "other"):
            with self.subTest(case=case):
                values = (2 if case == "delta" else 1, int(case == "other"), 0)
                before, first, second = self.frames(b=values, c=values)
                lines = {"duplicate": [price, price], "count": [price, count, count]}.get(case, [price])
                self.ocr.side_effect = [[price], lines,
                                        [self.line(324, "STP36消費")] if case == "price" else [price]]
                first[419:422, 461:466] = 255
                if case != "moving":
                    second[419:422, 461:466] = 255
                if case == "target":
                    first[304:307, 461:466] = 255
                if case == "header":
                    before[198:223, 277:402] = 0
                if case == "geometry":
                    badges = [(y, str(i)) for i, y in enumerate(self.anchors)]
                    self.badges.side_effect = [[(308, "different"), *badges[1:]], badges, badges]
                else:
                    self.badges.side_effect = None
                self.assertEqual(tier_review(before, self.point, first, second, revisit=True), (False, "conflict"))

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
