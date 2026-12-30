from unittest.mock import patch

import numpy as np
from django.test import SimpleTestCase

from .tier_rule import inspect_tier_counts, read_selected_counter


class TierPreflight(SimpleTestCase):
    def setUp(self):
        self.image = np.zeros((1200, 540, 3), np.uint8)
        anchors = [(308, "a"), (423, "b"), (538, "c"), (653, "d")]
        self.enterContext(patch("portal.tier_rule.badge_rows", return_value=anchors))
        self.lines = self.enterContext(patch("drapo.linux_ocr.read", return_value=[]))
        self.values = {308: 2, 423: 0, 538: 0, 653: 0}
        self.counters = self.enterContext(patch("portal.tier_rule._read_counters", return_value=self.values))
        zero = np.full((12, 8), 220, np.uint8)
        zero[2:-2, 2:-2] = 0
        two = zero.copy()
        two[2:5, :2] = two[7:10, -2:] = 0
        two[5:7] = 220
        self.bands = [(307, two), (424, zero), (538, zero.copy()), (652, zero.copy())]
        self.extract = self.enterContext(patch("portal.tier_rule.count_bands", return_value=self.bands))

    def test_zero_is_readable_without_an_extra_pass_or_a_new_public_field(self):
        point = (378, 414)
        self.assertEqual(read_selected_counter(self.image, point), "readable")
        self.extract.assert_called_once()
        self.lines.assert_called_once()
        self.counters.assert_called_once()
        self.assertEqual(inspect_tier_counts(self.image, point)[1], dict(row=2, stp=None, clears=0, selected=True))

    def test_same_ink_disagreement_is_localized_and_never_repairs_a_read(self):
        self.values[538] = 6
        self.bands[2][1][0, 0] = 0
        self.assertEqual(read_selected_counter(self.image, (378, 414)), "conflict")
        self.assertEqual(read_selected_counter(self.image, (378, 300)), "other_conflict")
        self.assertEqual(inspect_tier_counts(self.image, (378, 300))[2]["clears"], 6)
        self.values[538] = None
        self.assertEqual(read_selected_counter(self.image, (378, 530)), "unreadable")

    def test_missing_middle_band_never_shifts_a_neighbor_into_selection(self):
        self.bands.pop(1)
        self.values.pop(423)
        self.assertEqual(read_selected_counter(self.image, (378, 414)), "no_glyph")
        self.assertEqual(read_selected_counter(self.image, (378, 530)), "readable")
        self.bands[1] = (538, None)
        self.assertEqual(read_selected_counter(self.image, (378, 530)), "no_glyph")

    def test_no_unique_anchor_or_invalid_point_is_not_a_reading(self):
        for point in (None, (100, 414), (378, 480), (378, True)):
            self.assertEqual(read_selected_counter(self.image, point), "no_selection")
        self.bands.append(self.bands[1])
        self.assertEqual(read_selected_counter(self.image, (378, 414)), "no_selection")
