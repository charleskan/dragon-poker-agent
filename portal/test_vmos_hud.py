"""VMOS home digits rendered locally in an independent font. No player captures."""
from unittest import TestCase

import cv2 as cv
import numpy as np

from .vmos_hud import read_stats


def draw(frame, text, right, top, pitch=11):
    for ch in reversed(text):
        source = np.zeros((128, 128), np.uint8)
        cv.putText(source, ch, (10, 95), cv.FONT_HERSHEY_PLAIN, 3, 255, 4, cv.LINE_AA)
        x, y, w, h = cv.boundingRect(source)
        width = {"1": 5, "/": 7}.get(ch, 9)
        glyph = cv.resize(source[y:y+h, x:x+w], (width, 13), interpolation=cv.INTER_AREA)
        frame[top:top+13, right-width:right] = glyph[:, :, None]
        right -= pitch


def home(level="485", bag="163/280", stones="709"):
    frame = np.zeros((1200, 540, 3), np.uint8)
    draw(frame, level, 96, 65)
    draw(frame, bag, 124, 82)
    draw(frame, stones, 531, 65)
    return frame


class VmosHudTests(TestCase):
    def test_multiple_digits(self):
        self.assertEqual(read_stats(home()), dict(level=485, bag=163, bagLimit=280, stones=709))

    def test_long_card_counts_keep_the_first_digit(self):
        for used, limit in ((1234, 1500), (999, 1200)):
            with self.subTest(used=used):
                frame = home(bag=f"{used}/{limit}")
                self.assertEqual(read_stats(frame), dict(level=485, bag=used, bagLimit=limit, stones=709))

    def test_four_digit_limit_ends_just_before_the_left_stp_label(self):
        frame = home(bag="")
        frame[84:94, 11:37] = 220
        draw(frame, "2479/3210", 133, 82, pitch=10)
        frame[83:94, 137:153] = 240
        self.assertEqual(read_stats(frame), dict(level=485, bag=2479, bagLimit=3210, stones=709))

    def test_card_icon_is_ignored_but_a_clipped_digit_is_rejected(self):
        frame = home()
        frame[83:90, 30:37] = 255
        self.assertEqual(read_stats(frame)["bag"], 163)
        self.assertEqual(read_stats(home(bag="22345/25000")), {"level": 485, "stones": 709})

    def test_native_frame(self):
        raw = cv.resize(home("1", "9/9", "14"), (720, 1600), interpolation=cv.INTER_CUBIC)
        self.assertEqual(read_stats(raw), dict(level=1, bag=9, bagLimit=9, stones=14))

    def test_glossy_left_hand_stamina_bar_uses_digits_not_fill(self):
        frame = home("", "", "")
        bg = np.linspace(172, 45, 15)[:, None, None]
        strip = frame[82:97, 182:294]
        for available, total in ((180, 340), (654, 880), (855, 855)):
            strip[:] = 0
            draw(frame, f"{available}/{total}", 266, 83)
            strip[:] = bg + (195 - bg) * (strip / 255)
            self.assertEqual(read_stats(frame), dict(stp=available, capacity=total))
        strip[:] = bg
        self.assertEqual(read_stats(frame), {})

    def test_zero_is_a_reading(self):
        self.assertEqual(read_stats(home("8", "0/12", "0")), dict(level=8, bag=0, bagLimit=12, stones=0))

    def test_missing_fields_are_omitted(self):
        frame = home("", "", "")
        draw(frame, "1", 518, 808)  # Paid stones alone cannot indicate the total.
        self.assertEqual(read_stats(frame), {})
        draw(frame, "14", 518, 789)
        self.assertEqual(read_stats(frame), {"stones": 14})
        draw(frame, "15", 531, 65)
        self.assertEqual(read_stats(frame), {})

    def test_damaged_numbers_do_not_return_a_partial_value(self):
        frame = home()
        frame[65:78, 75:86] = 0  # Blank middle digit of the level.
        frame[84:92, 54:70] = 255  # Joined digits in the card count.
        self.assertEqual(read_stats(frame), {"stones": 709})

    def test_incomplete_or_invalid_fraction(self):
        for raw in ("16", "/80", "16/", "81/80", "8/0"):
            with self.subTest(raw=raw):
                self.assertEqual(read_stats(home("8", raw, "0")), {"level": 8, "stones": 0})
