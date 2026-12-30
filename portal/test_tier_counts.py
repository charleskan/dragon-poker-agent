from unittest import TestCase

import numpy as np

from .tier_counts import count_bands


def paint(image, mid, ten=False):
    row = image[mid-6:mid+7]
    yellow = (0, 230, 255)

    def box(x, w, color):
        row[:, x:x+w] = color
        row[2:-2, x+2:x+w-2] = 0

    for x in range(276, 365, 15):
        box(x, 11, 200)
    if ten:
        row[:, 367:371] = yellow
    start = 377 if ten else 366
    box(start, 9, yellow)
    box(start+11, 13, yellow)
    row[4:9, start+15:start+20] = yellow
    row[:, 430:500] = yellow
    return row


class TierCountsTest(TestCase):
    def setUp(self):
        self.image = np.zeros((1200, 540, 3), np.uint8)
        self.zero = paint(self.image, 364)

    def test_native_digits_exclude_label_suffix_and_status(self):
        ten = paint(self.image, 479, True)
        rows = count_bands(self.image)
        self.assertEqual([y for y, _ in rows], [308, 423])
        np.testing.assert_array_equal(rows[0][1], self.zero[:, 366:375, 1])
        np.testing.assert_array_equal(rows[1][1], ten[:, 367:386, 1])

    def test_missing_digit_clipped_suffix_and_unassigned_strokes(self):
        for x, end, color in ((367, 371, 0), (377, 386, 0), (398, 401, 0),
                              (373, 374, (0, 230, 255)), (371, 377, (0, 230, 255))):
            with self.subTest(x=x):
                image = self.image.copy()
                row = paint(image, 479, True)
                row[:, x:end] = color
                self.assertEqual(count_bands(image)[1], (423, None))

    def test_no_repeated_label(self):
        self.assertEqual(count_bands(self.image), [])
        row = paint(self.image, 479, True)
        row[:, 273:365] = 0
        self.assertEqual(count_bands(self.image), [])
