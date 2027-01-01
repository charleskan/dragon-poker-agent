from unittest import TestCase
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np

from scripts import calendar_frame as calendar


def token(text, confidence=.9, y=430):
    return dict(x=310, y=y, w=110, h=20, text=text, confidence=confidence)


class CalendarFrameTests(TestCase):
    def setUp(self):
        self.image = np.zeros((1200, 540, 3), np.uint8)
        self.data = {
            (1200, 540): [token("ログイン１２日目", .5), token("ボーナスをプレゼント", y=602), token("TAP", y=705)],
            (852, 1440): [token("ログイン 12日目"), token("ボーナス"), token("プレゼント")],
            (300, 1620): [token("EXP 87")],
            (93, 552): [token("ＴＡＰ！ ＳＣＲＥＥＮ！")],
        }
        for scale in (3, 6):
            width = 309*scale
            self.data[60*scale, width] = [token("HP"), token("EXP 87"), token("STP")]
            self.data[23*scale, width] = [token("ＨＰ:1200")]
            self.data[21*scale, width] = [token("exp"), token("８７", .5)]
            self.data[20*scale, width] = [token("stp27/140")]
        self.read = Mock(side_effect=lambda im: self.data[im.shape[:2]])
        self.rectangles = self.enterContext(patch.object(calendar, "rectangles", return_value=[]))
        self.seen = self.enterContext(patch.object(calendar, "seen", return_value=False))
        self.same = self.enterContext(patch.object(calendar, "same", return_value=True))
        self.enterContext(patch.object(calendar, "patterns", return_value={"bonus": [None]*3}))
        self.enterContext(patch.object(calendar, "read_stats", return_value=dict(stp=27, capacity=140)))

    def classify(self):
        return calendar.classify(self.image, "test", self.read)

    def test_digest_covers_the_normalized_image_and_both_gauge_scales_without_full_stamina(self):
        self.image = np.zeros((1600, 720, 3), np.uint8)
        self.image[66:81, 220:255] = 139
        im = cv.resize(self.image, (540, 1200), interpolation=cv.INTER_AREA)
        digest = calendar.calendar_digest(im, "test", gauges=True)
        self.assertEqual(self.classify(), (digest, True))
        self.assertEqual([c.args[0].shape[:2] for c in self.read.call_args_list], list(self.data))
        self.assertNotEqual(digest, calendar.calendar_digest(im, "other", gauges=True))
        for key in ([], [token("TAP")], [token("TAP"), token("SCREEN")], [token("TAP SCREEN?")]):
            self.data[93, 552] = key
            self.assertEqual(self.classify(), (digest, False))

    def test_uncertain_exact_tap_requires_a_second_exact_and_confident_scale(self):
        self.data[93, 552] = [token("TAP SCREEN", .49)]
        self.data[186, 1104] = [token("TAP! SCREEN!", .5)]
        digest = calendar.calendar_digest(self.image, "test", gauges=True)
        self.assertEqual(self.classify(), (digest, True))
        for result in ([], [token("TAPSCREEN", .49)], [token("TAP")], [token("TAP"), token("SCREEN")]):
            self.data[186, 1104] = result
            self.assertEqual(self.classify(), (digest, False))
        self.data[186, 1104] = [token("TAPSCREEN"), token("購入", .01)]
        self.assertIsNone(self.classify())
        self.data[93, 552] = [token("TAP")]
        self.data[186, 1104] = [token("TAPSCREEN")]
        self.assertEqual(self.classify(), (digest, False))

    def test_rejects_other_prompts_and_bad_capture_before_ocr(self):
        self.rectangles.return_value = [True]
        self.assertIsNone(self.classify())
        self.rectangles.return_value = []
        for other in ("title", "download", "depart", "depart_414", "reward", "ticket", "notice"):
            self.seen.side_effect = lambda im, k: k == other
            self.assertIsNone(self.classify())
        self.seen.side_effect = None
        self.same.return_value = False
        self.assertIsNone(self.classify())
        self.same.return_value = True
        for im in (None, self.image[:, :0], self.image[:500], self.image[:, :, 0]):
            self.assertIsNone(calendar.classify(im, "test", self.read))
        self.read.assert_not_called()

    def test_calendar_must_be_unique_ordered_and_confirmed_in_the_crop(self):
        day, gift, tap = self.data[1200, 540]
        for full in ([day, day, gift], [day, gift, gift], [dict(day, confidence=.49), gift],
                     [day, dict(gift, y=445)], [day, gift, dict(tap, x=1)], [day, gift, token("screen")]):
            with patch.dict(self.data, {(1200, 540): full}):
                self.assertIsNone(self.classify())
        for key, values in (((852, 1440), [token("ログイン112日目ボーナスプレゼント")]),
                            ((852, 1440), [token("ログイン12日目ボーナス")]), ((300, 1620), [])):
            with patch.dict(self.data, {key: values}):
                self.assertIsNone(self.classify())

    def test_rejects_even_low_confidence_risks_in_every_region_and_scale(self):
        for key, rows in list(self.data.items()):
            with patch.dict(self.data, {key: rows+[token("＠", .1)]}):
                self.assertIsNone(self.classify())
        for risk in ("パスワード", "購入", "別の端末", "はい", "消費", "＄", "キャンセル", "ダウンロード"):
            with patch.dict(self.data, {(93, 552): [token(risk)]}):
                self.assertIsNone(self.classify())

    def test_each_scale_must_recognize_the_corresponding_gauges_and_experience_digits(self):
        for scale in (3, 6):
            for height, values in ((60, []), (23, [token("CHP")]), (23, [token("SP")]),
                                   (21, [token("EXP"), token("2", .49)]), (21, [token("EXP3 STP")]),
                                   (20, [token("STP", .49)]), (20, [token("STP"), token("HP")])):
                with patch.dict(self.data, {(height*scale, 309*scale): values}):
                    self.assertIsNone(self.classify())
        with patch.object(calendar, "evidence_balance", return_value=None):
            self.assertIsNone(self.classify())
        self.read.side_effect = OSError
        self.assertIsNone(self.classify())
