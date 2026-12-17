"""Offline event discovery with real label matching and no device or vision service."""
from datetime import datetime, timedelta
from threading import Event
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.registration import JST, Unrecognized
from .cloud_vision import event_quests
from .cloud_visit import CloudVisit
from .menus import Labels, UnsafeMenu


def text(label, x, y, width=100):
    return dict(text=label, x=x, y=y, w=width, h=20, confidence=.98)


def page(*rows, footer=True):
    image = np.zeros((1200, 540, 3), dtype=np.uint8)
    if any(row["text"] == "ダンジョンへ" for row in rows):
        image[335:385, 93:447, 2] = 180
    if footer:
        rows += (text("ホーム", 10, 1102, 70),)
    return Labels(image, list(rows))


def home():
    return page(text("ダンジョン", 15, 934), text("スペシャル", 192, 934), text("カード", 190, 1103, 60))


def banner(name, y=770):
    now = datetime.now(JST)
    period = f"{now-timedelta(days=1):%m/%d%H:%M}～{now+timedelta(days=1):%m/%d%H:%M}まで"
    return text("イベントダンジョン" + name, 120, y-68, 280), text(period, 125, y, 285)


def detail(name):
    return page(text(name, 120, 144), text("ダンジョンへ", 155, 350, 230))


def difficulty(name, **options):
    return page(text(name + "【初級】", 277, 267, 210), text("STP最大12消費全3戦", 280, 316, 220), **options)


class EventScan(SimpleTestCase):
    def setUp(self):
        v = self.visit = CloudVisit(Mock(), Mock(), events_only=True)
        v.guard = Event()
        v.identity.owns.return_value = True
        v.login, v.move_verified, v.confirm_home = Mock(), Mock(), Mock()
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))

    def screens(self, *pages):
        self.visit.screen = Mock(side_effect=[
            (Frame(labels.image, PACKAGE, 1080, 2400, index), labels)
            if isinstance(labels, Labels) else labels
            for index, labels in enumerate(pages, 1)
        ])

    def moves(self):
        return [(menu.cue, menu.action) for _, menu in
                (c.args for c in self.visit.move_verified.call_args_list)]

    def test_one_round_trip_ends_on_confirmed_home_without_opening_list_again(self):
        v = self.visit
        self.screens(home(), page(*banner("魔法祭")), detail("魔法祭"), difficulty("魔法祭"), home())
        self.assertEqual(v.session(), 1)
        self.assertEqual(self.moves(), [("home", "special"), ("event_list", "collab"),
                                        ("collab", "difficulty"), ("difficulty", "home")])
        v.confirm_home.assert_called_once()
        self.assertTrue(v.scan_home)
        self.assertEqual((v.scan_stage, v.scan_error), ("done", ""))
        quest, = event_quests(v.activities)
        self.assertEqual((quest.jp, quest.difficulty, quest.stp), ("魔法祭", "初級", 12))

    def test_known_list_without_dated_banner_can_be_displayed_only(self):
        v = self.visit
        self.screens(home(), page(text("チャレンジダンジョン", 115, 352)), home())
        v.session()
        self.assertEqual(v.activities["rows"][0]["status"], "special")
        self.assertFalse(v.activities["keys"])
        self.assertTrue(v.scan_home)
        self.assertEqual(self.moves(), [("home", "special"), ("event_list", "home")])

    def test_missing_entry_on_known_detail_does_not_block_a_later_banner(self):
        first, second = "三国志", "魔法祭"
        rows = [*banner(first, 460), *banner(second)]
        self.screens(home(), page(*rows), page(text(first, 124, 155)), home(),
                     home(), page(*rows), detail(second), difficulty(second), home())
        v = self.visit
        v.session()
        self.assertEqual([r["status"] for r in v.activities["rows"]], ["unverified", "ready"])
        self.assertEqual([q.jp for q in event_quests(v.activities)], [second])
        self.assertIn("待核對", v.scan_error)
        self.assertTrue(v.scan_home)
        self.assertEqual(self.moves().count(("collab", "home")), 1)
        self.assertEqual(self.moves().count(("home", "special")), 2)

    def test_new_banner_in_the_same_position_cannot_take_over_an_earlier_target(self):
        self.screens(home(), page(*banner("三国志", 460), *banner("魔法祭")),
                     detail("三国志"), difficulty("三国志"), home(),
                     home(), page(*banner("花火祭")), home())
        v = self.visit
        v.session()
        self.assertEqual([q.jp for q in event_quests(v.activities)], ["三国志"])
        self.assertEqual(self.moves().count(("event_list", "collab")), 1)
        self.assertEqual(self.moves()[-1], ("event_list", "home"))
        self.assertIn("待核對", v.scan_error)
        self.assertTrue(v.scan_home)

    def test_readable_difficulty_without_cost_is_not_playable(self):
        self.screens(home(), page(*banner("魔法祭")), detail("魔法祭"),
                     page(text("魔法祭【初級】", 277, 267, 210)), home())
        v = self.visit
        v.session()
        self.assertEqual(v.activities["rows"][0]["status"], "unverified")
        self.assertFalse(v.activities["keys"])
        self.assertTrue(v.scan_home)
        self.assertEqual(self.moves()[-1], ("difficulty", "home"))

    def test_failed_return_keeps_the_verified_tier_without_a_blind_tap(self):
        self.screens(home(), page(*banner("魔法祭")), detail("魔法祭"), difficulty("魔法祭", footer=False))
        v = self.visit
        v.session()
        self.assertEqual(len(list(event_quests(v.activities))), 1)
        self.assertFalse(v.scan_home)
        self.assertEqual(v.scan_stage, "return_home")
        self.assertIn("未能確認已返回", v.scan_error)
        self.assertEqual(len(self.moves()), 3)
        v.confirm_home.assert_not_called()

    def test_return_ack_alone_is_not_proof_of_home(self):
        self.screens(home(), page(*banner("魔法祭")), detail("魔法祭"), difficulty("魔法祭"),
                     Unrecognized("OCR_SECRET_ROLE"))
        v = self.visit
        v.session()
        self.assertEqual(len(v.activities["keys"]), 1)
        self.assertFalse(v.scan_home)
        self.assertEqual(v.scan_stage, "return_home")
        self.assertNotIn("OCR_SECRET_ROLE", v.scan_error + str(v.update.call_args_list))
        self.assertEqual(self.moves().count(("difficulty", "home")), 1)

    def test_lost_ack_does_not_retry_or_attempt_an_unverified_return(self):
        self.screens(home(), page(*banner("三国志", 450), *banner("魔法祭")))
        v = self.visit
        v.move_verified.side_effect = [None, UnsafeMenu("沒有收到手機操作確認，沒有重送。")]
        with self.assertRaisesRegex(UnsafeMenu, "沒有重送"):
            v.session()
        self.assertEqual(len(v.activities["rows"]), 2)
        self.assertFalse(v.activities["keys"])
        self.assertFalse(v.scan_home)
        self.assertEqual(self.moves(), [("home", "special"), ("event_list", "collab")])

    def test_role_change_never_replaces_the_list(self):
        self.screens(home(), page(*banner("三国志")))
        v = self.visit
        v.identity.owns.side_effect = [True, False]
        with self.assertRaisesRegex(UnsafeMenu, "所屬角色"):
            v.session()
        self.assertIsNone(v.activities)
        self.assertEqual(self.moves(), [("home", "special")])

    def test_stop_during_a_partial_scan_propagates_without_a_return_gesture(self):
        self.screens(home(), page(*banner("魔法祭")))
        v = self.visit

        def move(frame, menu):
            if menu.cue == "event_list":
                v.guard.set()
                v.check()

        v.move_verified.side_effect = move
        with self.assertRaisesRegex(Unrecognized, "已停止同步"):
            v.session()
        self.assertEqual(self.moves(), [("home", "special"), ("event_list", "collab")])
