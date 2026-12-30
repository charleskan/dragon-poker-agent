from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.quests import Quest
from drapo.registration import Unrecognized
from .menu_session import Step
from .vmos_route import V08Route


def row(text, x, y, confidence=.95):
    return dict(text=text, x=x-32, y=y-10, w=64, h=20, confidence=confidence)


def tap(x, y):
    return dict(op="tap", x=2*x, y=2*y)


class ShortageTests(SimpleTestCase):
    def setUp(self):
        self.route = V08Route(Mock(), Mock(), Quest("test", "星祭", "星祭", 0, 24, "星祭【上級】", vmos_event=True))
        self.route.screen_log = SimpleNamespace(seek_shortage=True)
        self.image = np.zeros((1200, 540, 3), np.uint8)
        self.image[:100] = 90
        self.image[616:657, 225:320] = (0, 220, 0)
        self.read = self.enterContext(patch("portal.vmos_route.recognize"))
        self.read.return_value = [row("キャンセル", 110, 637), row("部屋作成", 272, 637), row("参加する", 425, 637),
                                  row("デッキ選択して部屋作成", 270, 704)]
        self.title = self.enterContext(patch("portal.vmos_route.single_line", return_value=("星祭 [上級]", .94)))

    def test_only_explicit_probe_changes_the_entry_goal(self):
        session = self.route.menu_session
        frame = SimpleNamespace(image=self.image, number=1, captured=1.)
        with patch.object(session, "read", return_value=SimpleNamespace(choice="wait")) as read:
            for flag in (None, False, 1, "true", True):
                self.route.screen_log.seek_shortage = flag
                self.route.request(frame, False, 20.)
                goal = read.call_args.kwargs["goal"]
                self.assertEqual(read.call_args.kwargs["phase"], "event_run")
                self.assertIn("星祭【上級】", goal)
                self.assertIn("24 STP", goal)
                self.assertEqual("Call stop immediately" in goal, flag is True)
                self.assertEqual("short of STP" in goal, flag is not True)
                if flag is not True:
                    self.assertFalse(self.route.shortage_input_allowed(self.image, tap(272, 637)))
            self.route.request(frame, True, 20.)
            self.assertEqual(read.call_args.kwargs["phase"], "results")
            self.assertNotIn("shortage", read.call_args.kwargs["goal"])
        self.read.assert_not_called()

    def test_only_upper_create_in_same_named_difficulty(self):
        allowed = self.route.shortage_input_allowed
        self.assertTrue(allowed(self.image, tap(272, 637)))
        self.assertFalse(self.read.call_args.args[0][:106].any())
        self.assertTrue(self.image[:100].all())
        for action in (tap(270, 704), tap(110, 637), tap(425, 637), dict(op="back"),
                       dict(op="swipe", x=544, y=1274), dict(op="tap", x=True, y=1274), tap(272, 637) | {"extra": 1}):
            self.assertFalse(allowed(self.image, action))
        self.read.assert_called_once()
        for heading in (("星祭【初級】", .98), ("夏祭【上級】", .98), ("星祭【上級】", .1), None):
            self.title.return_value = heading
            self.assertFalse(allowed(self.image, tap(272, 637)))

    def test_acknowledged_button_cannot_repeat_and_departure_stops_all_taps(self):
        for previous, target in (((411, 513), (272, 637)), ((667, 570), (360, 684)),
                                 ((303, 930), (164, 1116)), ((303, 930), (272, 637))):
            with self.subTest(previous=previous, target=target):
                self.route.menu_session.pending = Step("event_run", "tap", points=previous)
                self.assertFalse(self.route.shortage_input_allowed(self.image, tap(*target)))
        self.read.assert_not_called()

    def test_recruitment_requires_preselected_two_and_acknowledged_create(self):
        self.read.return_value = [row("募集条件", 270, 180), row("2人以上で冒険", 270, 269), row("選択", 360, 684)]
        self.title.return_value = "募集条件", .98
        self.image[664:700, 312:408] = (0, 220, 0)
        allowed = self.route.shortage_input_allowed
        self.assertFalse(allowed(self.image, tap(360, 684)))
        self.route.menu_session.pending = Step("event_run", "tap", points=(505, 530))
        self.assertFalse(allowed(self.image, tap(360, 684)))
        self.image[261:277, 118:134] = (0, 255, 0)
        self.assertTrue(allowed(self.image, tap(360, 684)))
        self.route.menu_session.pending = Step("event_run", "tap", points=(411, 513))
        self.assertTrue(allowed(self.image, tap(360, 684)))
        self.route.menu_session.pending = Step("event_run", "tap", points=(505, 585))
        self.assertFalse(allowed(self.image, tap(360, 684)))

    def test_party_departure_cannot_approve_a_foreground_prompt(self):
        self.image[1098:1128, 45:275] = (0, 0, 245)
        self.image[220:245] = 85
        party = [row("パーティーメンバー募集中", 270, 167), row("出発する", 164, 1116)]
        self.read.return_value = party
        allowed = self.route.shortage_input_allowed
        self.assertTrue(allowed(self.image, tap(164, 1116)))
        self.assertFalse(self.read.call_args.args[0][220:245].any())
        for text in ("STPが足りません", "不足", "回復", "復活", "購入", "同意", "確認", "承認", "よろしいですか",
                     "はい", "いいえ", "ＹＥＳ", "ＮＯ", "OK", "他の端末", "パスワード", "入力", "竜石"):
            with self.subTest(text=text):
                self.read.return_value = party + [row(c, 270, 600, .1) for c in text]
                self.assertFalse(allowed(self.image, tap(164, 1116)))
        self.read.return_value = party + [row("別の操作", 165, 1117)]
        self.assertFalse(allowed(self.image, tap(164, 1116)))
        self.read.side_effect = Unrecognized("unavailable")
        self.assertFalse(allowed(self.image, tap(164, 1116)))
