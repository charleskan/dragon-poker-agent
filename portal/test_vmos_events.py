"""V08 event discovery uses isolated line crops only on recognized menus."""
from datetime import datetime, timedelta
from unittest.mock import patch

from django.test import SimpleTestCase
import numpy as np

from drapo.discovery import detail_controls, entry_point, listing, snapshot
from drapo.registration import JST, Unrecognized, extract_open
from .menus import UnsafeMenu
from .test_event_scan import banner, text
from .vmos_events import banner_rows
from .vmos_visit import _event_labels


class EventReader(SimpleTestCase):
    def setUp(self):
        self.image = np.zeros((1200, 540, 3), np.uint8)
        self.now = datetime.now(JST)
        self.period = f"{self.now-timedelta(days=1):%m/%d%H:%M}~{self.now+timedelta(days=1):%m/%d%H:%M}まで!"

    def test_banner_reads_only_centred_white_date_and_attached_caption(self):
        self.image[775:787, 144:396] = 255
        self.image[710:724, 143:397, 2] = 220
        self.image[946:960, 20:200] = 255
        with patch("portal.vmos_events.single_line", side_effect=[
                (self.period, .89), ("コラボダンジョン夏祭り", .87)]) as read:
            rows = banner_rows(self.image)
        self.assertEqual(read.call_count, 2)
        item, = listing(rows, self.now)
        self.assertEqual((item["title"], item["status"], item["y"]), ("夏祭り", "pending", 775))

    def test_missing_or_uncertain_text_cannot_create_a_dungeon(self):
        self.image[765:781, 144:396] = 255
        for result in (None, ("11:59まで!", .92), (self.period, .55)):
            with patch("portal.vmos_events.single_line", return_value=result):
                self.assertEqual(banner_rows(self.image), [])
        with patch("portal.vmos_events.single_line", return_value=(self.period, .90)):
            item, = listing(banner_rows(self.image), self.now)
        self.assertEqual(item["status"], "special")

    def test_icon_noise_cannot_suppress_a_visible_list_or_bypass_an_account_prompt(self):
        for icon in ("@", "@o", "x)@&", "p@", "@abc", "name@example.org", "メール", "竜石", "ショップ",
                     "スキルチャージ", "無課金", "ログインボーナス"):
            labels = _event_labels(self.image, [text(icon, 74, 64), *banner("夏祭り")], "event_list")
            self.assertTrue(labels.event_page("event_list", ""))
        shop = _event_labels(self.image, [text("ショップ", 74, 673), *banner("夏祭り")], "event_list")
        self.assertFalse(shop.event_page("event_list", ""))
        for message in ("パスワード", "購入", "ログインID", "機種変更", "引き継ぎ", "支払い", "竜石を消費",
                        "竜石を1個消費しますか", "竜石を1個使ってSTPを回復", "竜石で回復"):
            with self.assertRaises(UnsafeMenu):
                _event_labels(self.image, [text(message, 85, 320)], "event_list")
        rows = [text("@", 53, 720), dict(text("購入", 10, 500), confidence=.1)]
        self.assertEqual(_event_labels(self.image, rows, "event_list").clear, rows[:1])
        for words in (("購入", "しますか"), ("パス", "ワード"), ("機種", "変更")):
            with self.assertRaises(UnsafeMenu):
                _event_labels(self.image, [dict(text(word, 85, 320), confidence=.1) for word in words], "event_list")

    def test_raw_full_screen_cost_cannot_unlock_a_tier_even_if_plausible(self):
        raw = [text("夏祭り【上級】", 277, 399), text("STP最大50消費全3戦", 280, 448)]
        with patch("portal.vmos_visit.difficulty_rows", return_value=[]):
            labels = _event_labels(self.image, raw, "difficulty")
        self.assertEqual(labels.clear, raw[:1])

    def test_offset_is_specific_to_v08_and_does_not_move_other_platforms(self):
        rows = [list(banner("夏祭り")), [text("夏祭り", 120, 212), text("ダンジョンへ", 155, 480, 230)],
                [text("夏祭り【初級】", 277, 284, 210), text("STP最大24消費全3戦", 280, 333, 220)]]
        shots = [self.image.copy() for _ in range(3)]
        shots[1][465:515, 93:447, 2] = 180
        args = shots, rows, self.now, None, "夏祭り", "初級"
        with self.assertRaises(Unrecognized):
            extract_open(*args)
        data, _ = extract_open(*args, tier_offset=17)
        self.assertEqual((data["row"], data["cost"]), (0, 24))

    def test_shifted_and_scrolled_banners_follow_their_dates(self):
        self.image[229:242, 42:295] = 255
        self.image[160:174, 41:295, 2] = 220
        with patch("portal.vmos_events.single_line", side_effect=[
                (self.period, .91), ("コラボダンジョン星祭り", .92)]):
            item, = listing(banner_rows(self.image), self.now)
        self.assertEqual(item["title"], "星祭り")
        left, top, right, bottom = item["bounds"]
        self.assertTrue(left < 165 < right and top < 160 < bottom < 229)
        self.assertNotIn("bounds", snapshot([item])["rows"][0])

    def test_moved_entrance_keeps_exact_heading_and_red_target_checks(self):
        header, button = text("星祭り", 221, 303), text("ダンジョンへ", 42, 701, 210)
        rows = [header, button]
        with self.assertRaises(Unrecognized):
            detail_controls(self.image, rows, "星祭り")
        self.image[686:736, 42:252, 2] = 210
        self.assertEqual(entry_point(self.image, rows, "星祭り"), (147, 711))
        for bad in ([dict(header, text="新星祭り"), button], [dict(header, y=901), button],
                    [header, button, dict(button, y=612)]):
            with self.assertRaises(Unrecognized):
                detail_controls(self.image, bad, "星祭り")
