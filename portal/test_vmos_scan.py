"""Offline event visits with synthetic frames, typed decisions and real metadata validation."""
from datetime import datetime, timedelta
from threading import Event
from unittest.mock import Mock, call, patch

from django.test import SimpleTestCase

from drapo.registration import JST, Unrecognized
from .cloud_vision import event_quests
from .menus import UnsafeMenu
from .test_event_scan import banner, text
from .test_vmos_navigation import Phone, decision, screen
from .vmos_scan import scan
from .vmos_visit import VmosVisit


NAME = "魔法祭"
OPEN = decision("collab", (259, 695))
ENTER = decision("difficulty", (274, 502))
HOME = decision("home", (46, 1136))
DETAIL = [text(NAME, 261, 210, 178), text("コラボダンジョンへ", 89, 490, 362)]
TIERS = [text(NAME + "【初級】", 274, 284), text("STP最大24消費全3戦", 277, 333),
         text(NAME + "【上級】", 274, 399), text("STP最大60消費全3戦", 277, 448)]


class Scan(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        self.enterContext(patch("portal.vmos_visit.banner_rows", return_value=[]))
        self.enterContext(patch("portal.vmos_visit.detail_rows", return_value=[]))
        self.tiers = self.enterContext(patch("portal.vmos_visit.difficulty_rows", return_value=TIERS))
        self.ocr = self.enterContext(patch("portal.vmos_scan.recognize"))
        self.items = list(banner(NAME))

    def visit(self, readings, answers):
        self.ocr.side_effect = readings
        v = VmosVisit(Mock(), Mock(), events_only=True)
        frames = [screen() for _ in readings]
        for frame in frames:
            frame[470:530, 93:447, 2] = 180
        v.phone, v.sequence, v.guard = Phone(*frames), None, Event()
        v.pause, v.memory, v.menu = Mock(), Mock(), Mock(side_effect=answers)
        v.open_special = Mock(side_effect=lambda: setattr(v, "_event_step", ("home", "special", "event_list")))
        v.confirm_return = Mock(side_effect=lambda: v._confirm_event_step("home"))
        v.screen = Mock(side_effect=AssertionError("unexpected second observation"))
        return v

    def test_events_session_uses_one_jev_observation_per_action_and_confirms_home(self):
        detail = screen()
        detail[470:530, 93:447, 2] = 180
        v = VmosVisit(Mock(), Mock(), events_only=True)
        v.phone, v.sequence, v.guard = Phone(screen(), screen(), detail, screen(), screen()), None, Event()
        v.memory, v.pause, v.runner, v.rental = Mock(), Mock(), Mock(), Mock()
        v.identity.owns.return_value = True
        self.ocr.side_effect = [self.items, DETAIL, []]
        answers = [decision("home"), decision("special", (252, 951)), OPEN, ENTER, HOME, decision("home")]
        with patch("portal.vmos_visit.read_menu", side_effect=answers) as model:
            self.assertEqual(v.session(), 1)
        self.assertEqual(model.call_count, 6)
        self.assertEqual(len(v.phone.actions), 4)
        self.assertEqual(v.scan_stage, "done")
        self.assertTrue(v.scan_home)
        self.assertEqual(len(v.activities["keys"]), 2)
        v.memory.record.assert_called_with("difficulty", "home", "home")

    def test_one_read_per_page_with_distinct_model_points_and_verified_successors(self):
        rows = [text("チャレンジダンジョン", 120, 354), text("タワーダンジョン", 120, 497), *self.items]
        v = self.visit([rows, DETAIL, []], [OPEN, ENTER, HOME])
        scan(v)
        self.assertEqual((v.scan_stage, v.scan_error, v.scan_home), ("done", "", True))
        self.assertEqual(len(v.activities["rows"]), 3)
        self.assertEqual([(q.difficulty, q.stp) for q in event_quests(v.activities)], [("初級", 24), ("上級", 60)])
        self.assertEqual(self.ocr.call_count, 3)
        self.assertEqual(v.phone.actions, [(1, dict(op="tap", x=518, y=1390)),
                                          (3, dict(op="tap", x=548, y=1004)),
                                          (5, dict(op="tap", x=92, y=2272))])
        self.assertEqual(v.memory.record.call_args_list, [
            call("home", "special", "event_list"), call("event_list", "collab", "collab"),
            call("collab", "difficulty", "difficulty"), call("difficulty", "home", "home")])
        self.assertEqual([list(c.kwargs["options"]) for c in v.menu.call_args_list],
                         [["collab"], ["difficulty"], ["home"]])
        self.assertNotIn(NAME, str([c.kwargs for c in v.menu.call_args_list]))

    def test_wait_discards_transitional_coordinate_and_requires_new_metadata(self):
        moved = list(banner(NAME, 530))
        v = self.visit([self.items, moved, DETAIL[:1]], [decision("wait"), decision("collab", (250, 440)), HOME])
        scan(v)
        self.assertEqual(v.phone.actions[0], (2, dict(op="tap", x=500, y=880)))
        self.assertFalse(v.activities["keys"])
        self.assertIn("待核對", v.scan_error)

    def test_home_can_move_without_a_local_footer_match(self):
        v = self.visit([self.items, DETAIL, []], [OPEN, ENTER, decision("home", (195, 1105))])
        scan(v)
        self.assertEqual(v.phone.actions[-1], (5, dict(op="tap", x=390, y=2210)))
        self.assertTrue(v.scan_home)

    def test_loading_has_a_deadline_and_cannot_record_a_transition(self):
        v = self.visit([[]], [decision("wait")])
        with patch("portal.vmos_scan.monotonic", side_effect=[0, 1, 21]), self.assertRaises(Unrecognized):
            scan(v)
        self.assertFalse(v.phone.actions)
        self.assertIsNone(v.activities)
        v.memory.record.assert_not_called()

    def test_different_banner_wrong_entrance_or_tier_in_place_of_home_never_taps(self):
        for index, point in enumerate(((270, 400), (400, 728), (356, 285))):
            with self.subTest(index=index):
                answers = [OPEN, ENTER, HOME]
                answers[index] = decision(answers[index].choice, point)
                v = self.visit([self.items, DETAIL, []], answers)
                with self.assertRaisesRegex(Unrecognized, "不一致"):
                    scan(v)
                self.assertEqual(len(v.phone.actions), index)
                self.assertEqual(len(v.activities["keys"]), 2 if index == 2 else 0)
                self.assertFalse(v.scan_home)

    def test_changed_detail_title_or_stop_never_opens_dungeon(self):
        for rows, result in (([text("新" + NAME, 120, 145), DETAIL[1]], ENTER), (DETAIL, UnsafeMenu("blocked"))):
            v = self.visit([self.items, rows], [OPEN, result])
            with self.assertRaises(Unrecognized):
                scan(v)
            self.assertEqual(len(v.phone.actions), 1)
            self.assertFalse(v.activities["keys"])
            v.memory.record.assert_called_once_with("home", "special", "event_list")

    def test_changed_name_expiry_or_duplicate_cannot_replace_original_on_later_visit(self):
        now = datetime.now(JST)
        period = f"{now-timedelta(days=1):%m/%d%H:%M}～{now+timedelta(days=2):%m/%d%H:%M}まで"
        first = [*banner("三国志", 460), *self.items]
        for replacement in (list(banner("新" + NAME)), [self.items[0], dict(self.items[1], text=period)],
                            [*self.items, *banner(NAME, 460)]):
            v = self.visit([first, [text("三国志", 120, 145)], replacement],
                           [decision("collab", (270, 365)), HOME, HOME])
            scan(v)
            self.assertEqual([r["status"] for r in v.activities["rows"]], ["unverified", "unverified"])
            self.assertEqual(len(v.phone.actions), 3)
            self.assertTrue(v.scan_error)
            self.assertTrue(v.scan_home)

    def test_at_most_four_events_even_when_five_are_visible(self):
        banners = [(f"活動{n}", 305 + 170*n) for n in range(5)]
        listing = [row for name, y in banners for row in banner(name, y)]
        readings, answers = [], []
        for name, y in banners[:4]:
            readings.extend([listing, [text(name, 120, 145)]])
            answers.extend([decision("collab", (270, y-90)), HOME])
        v = self.visit(readings, answers)
        scan(v)
        self.assertEqual(v.open_special.call_count, 4)
        self.assertEqual(v.confirm_return.call_count, 4)
        self.assertEqual(v.activities["rows"][-1]["status"], "pending")
        self.assertTrue(v.scan_error)

    def test_without_matching_cost_cannot_reuse_full_page_price_or_old_tiers(self):
        self.tiers.return_value = TIERS[:1]
        v = self.visit([self.items, DETAIL, [TIERS[1]]], [OPEN, ENTER, HOME])
        v.activities = {"keys": ["old"], "events": {"old": {}}}
        scan(v)
        self.assertFalse(v.activities["events"])
        self.assertFalse(v.activities["keys"])
        self.assertTrue(v.scan_error)

    def test_unpriced_tier_does_not_discard_other_verified_levels(self):
        self.tiers.return_value = TIERS[:3]
        v = self.visit([self.items, DETAIL, []], [OPEN, ENTER, HOME])
        scan(v)
        self.assertEqual([(q.difficulty, q.stp) for q in event_quests(v.activities)], [("初級", 24)])
        self.assertTrue(v.scan_error)
        self.assertTrue(v.scan_home)

    def test_failed_return_keeps_new_tiers_but_cannot_teach_home_transition(self):
        v = self.visit([self.items, DETAIL, []], [OPEN, ENTER, HOME])
        v.confirm_return.side_effect = Unrecognized("role changed")
        with self.assertRaises(Unrecognized):
            scan(v)
        self.assertEqual(len(v.activities["keys"]), 2)
        self.assertEqual((v.scan_stage, v.scan_home), ("return_home", False))
        v.memory.record.assert_called_with("collab", "difficulty", "difficulty")

    def test_no_resend_on_lost_ack_or_expiry_in_the_input_queue(self):
        for lost in (True, False):
            v = self.visit([self.items], [OPEN])
            send = v.phone.act

            def delayed(action, *, frame, before_input):
                if lost:
                    send(action, frame=frame, before_input=before_input)
                    return None
                with patch("portal.vmos_visit.datetime") as clock:
                    clock.now.return_value = datetime.now(JST) + timedelta(days=4)
                    before_input()
                self.fail("expired banner")

            v.phone.act = Mock(side_effect=delayed)
            with self.assertRaises(UnsafeMenu if lost else Unrecognized):
                scan(v)
            v.phone.act.assert_called_once()
            self.assertEqual(len(v.phone.actions), int(lost))
            v.memory.record.assert_called_once_with("home", "special", "event_list")
