"""Offline event visits with synthetic frames, typed decisions and real metadata validation."""
from datetime import datetime, timedelta
from threading import Event
from unittest.mock import Mock, call, patch

from django.test import SimpleTestCase, TestCase

from drapo.jev import Box, Decision
from drapo.registration import JST, Unrecognized
from drapo.vision_agent import RecoveryDecision
from .cloud_vision import event_quests
from .menus import UnsafeMenu
from .models import Tenant
from .test_event_scan import banner, text
from .test_vmos_navigation import Phone, decision, screen as game_screen
from .visual_memory import Memory
from .vmos_scan import scan
from .vmos_visit import VmosVisit


NAME = "魔法祭"
OPEN = decision("collab", (259, 695))
ENTER = decision("difficulty", (274, 502))
HOME = decision("home", (46, 1136))
SCROLL = Decision("scroll", .99, .99, Box(.46, .12, .78, .81, .99))
DETAIL = [text(NAME, 261, 210, 178), text("コラボダンジョンへ", 89, 490, 362)]
TIERS = [text(NAME + "【初級】", 274, 284), text("STP最大24消費全3戦", 277, 333),
         text(NAME + "【上級】", 274, 399), text("STP最大60消費全3戦", 277, 448)]


def screen(**options):
    image = game_screen(**options)
    image[153:850:4] = 32  # Give synthetic event labels and buttons visible contrast.
    return image


class Scan(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        self.enterContext(patch("portal.menu_session.recognize", return_value=[]))
        self.enterContext(patch("portal.vmos_visit.banner_rows", return_value=[]))
        self.enterContext(patch("portal.vmos_visit.detail_rows", return_value=[]))
        self.tiers = self.enterContext(patch("portal.vmos_visit.difficulty_rows", return_value=TIERS))
        self.ocr = self.enterContext(patch("portal.vmos_scan.recognize"))
        self.items = list(banner(NAME))

    def visit(self, readings, answers):
        # Each gesture gets a fresh local check after Jev. A tuple models a
        # different observation on the second capture.
        observations = []
        for rows, answer in zip(readings, answers, strict=True):
            if isinstance(rows, tuple):
                observations.extend(rows)
            elif isinstance(answer, Exception) or answer.choice == "wait":
                observations.append(rows)
            else:
                observations.extend([rows, rows])
        self.ocr.side_effect = observations
        v = VmosVisit(Mock(), Mock(), events_only=True)
        frames = [screen() for _ in observations]
        for frame in frames:
            frame[470:530, 93:447, 2] = 180
        v.phone, v.sequence, v.guard = Phone(*frames), None, Event()
        v.pause, v.memory, v.menu = Mock(), Mock(), Mock(side_effect=answers)
        v.menu_session.memory = v.memory
        v.open_special = Mock(side_effect=lambda: v.menu_session.sent("home", "special"))
        v.confirm_return = Mock(side_effect=lambda: v.menu_session.observed("home"))
        return v

    def test_events_session_uses_one_jev_observation_per_action_and_confirms_home(self):
        detail = screen()
        detail[470:530, 93:447, 2] = 180
        v = VmosVisit(Mock(), Mock(), events_only=True)
        v.phone, v.sequence, v.guard = Phone(screen(), screen(), screen(), screen(), detail, detail,
                                            screen(), screen(), screen()), None, Event()
        v.memory, v.pause, v.runner, v.rental = Mock(), Mock(), Mock(), Mock()
        v.identity.owns.return_value = True
        self.ocr.side_effect = [self.items, self.items, DETAIL, DETAIL, [], []]
        answers = [decision("home"), decision("special", (252, 951)), OPEN, ENTER, HOME, decision("home")]
        with patch("portal.vmos_visit.read_menu", side_effect=answers) as model:
            self.assertEqual(v.session(), 1)
        self.assertEqual(model.call_count, 6)
        self.assertEqual(len(v.phone.actions), 4)
        self.assertEqual(v.scan_stage, "done")
        self.assertTrue(v.scan_home)
        self.assertEqual(len(v.activities["keys"]), 2)
        v.memory.record.assert_called_with("difficulty", "home", "home")

    def test_one_decision_and_two_local_reads_per_page_with_verified_successors(self):
        rows = [text("チャレンジダンジョン", 120, 354), text("タワーダンジョン", 120, 497), *self.items]
        v = self.visit([rows, DETAIL, []], [OPEN, ENTER, HOME])
        scan(v)
        self.assertEqual((v.scan_stage, v.scan_error, v.scan_home), ("done", "", True))
        self.assertEqual(len(v.activities["rows"]), 3)
        self.assertEqual([(q.difficulty, q.stp) for q in event_quests(v.activities)], [("初級", 24), ("上級", 60)])
        self.assertEqual(self.ocr.call_count, 6)
        self.assertEqual(v.phone.actions, [(2, dict(op="tap", x=518, y=1390)),
                                          (5, dict(op="tap", x=548, y=1004)),
                                          (8, dict(op="tap", x=92, y=2272))])
        self.assertEqual(v.memory.record.call_args_list, [
            call("home", "special", "event_list"), call("event_list", "collab", "collab"),
            call("collab", "difficulty", "difficulty"), call("difficulty", "home", "home")])
        self.assertEqual([list(c.kwargs["options"]) for c in v.menu.call_args_list],
                         [["scroll", "collab"], ["difficulty"], ["scroll", "home"]])
        for c in v.menu.call_args_list:
            self.assertNotIn(NAME, str((c.kwargs["options"], c.kwargs["goal"])))

    def test_wait_discards_transitional_coordinate_and_requires_new_metadata(self):
        self.tiers.return_value = []
        moved = list(banner(NAME, 530))
        v = self.visit([self.items, moved, DETAIL[:1]], [decision("wait"), decision("collab", (250, 440)), HOME])
        scan(v)
        self.assertEqual(v.phone.actions[0], (3, dict(op="tap", x=500, y=880)))
        self.assertFalse(v.activities["keys"])
        self.assertIn("待核對", v.scan_error)

    def test_home_can_move_without_a_local_footer_match(self):
        v = self.visit([self.items, DETAIL, []], [OPEN, ENTER, decision("home", (195, 1105))])
        scan(v)
        self.assertEqual(v.phone.actions[-1], (8, dict(op="tap", x=390, y=2210)))
        self.assertTrue(v.scan_home)

    def test_loading_has_a_deadline_and_cannot_record_a_transition(self):
        v = self.visit([[]], [decision("wait")])
        with patch("portal.vmos_scan.monotonic", side_effect=[0, 1, 61]), self.assertRaises(Unrecognized):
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

    def test_every_visible_event_is_inspected_once(self):
        self.tiers.return_value = []
        banners = [(f"活動{n}", 305 + 170*n) for n in range(5)]
        listing = [row for name, y in banners for row in banner(name, y)]
        readings, answers = [], []
        for name, y in banners:
            readings.extend([listing, [text(name, 120, 145)]])
            answers.extend([decision("collab", (270, y-90)), HOME])
        v = self.visit(readings, answers)
        scan(v)
        self.assertEqual(v.open_special.call_count, 5)
        self.assertEqual(v.confirm_return.call_count, 5)
        self.assertEqual(v.activities["rows"][-1]["status"], "unverified")
        self.assertTrue(v.scan_error)

    def test_list_scroll_discovers_more_banners_and_revisits_by_identity_after_reordering(self):
        other = "三国志"
        top = [*self.items, *banner(other, 440)]
        bottom = [*banner(other, 420), *banner("夏休み", 780)]
        reordered = [*banner(other, 710), *banner(NAME, 456)]
        v = self.visit([top, bottom, [text(other, 120, 130)], reordered, [],
                        reordered, bottom, [text("夏休み", 120, 130)]],
                       [SCROLL, decision("collab", (262, 354)), HOME, decision("collab", (258, 381)), HOME,
                        SCROLL, decision("collab", (270, 698)), HOME])
        scan(v)
        self.assertEqual([b["title"] for b in v.activities["rows"]], [other, NAME, "夏休み"])
        self.assertEqual([a["op"] for _, a in v.phone.actions],
                         ["swipe", "tap", "tap", "tap", "tap", "swipe", "tap", "tap"])
        self.assertEqual(len(v.activities["keys"]), 2)
        self.assertTrue(v.scan_home)

    def test_direct_difficulty_after_category_recovery_keeps_the_dated_event_identity(self):
        category = [text("期間限定イベント", 138, 396)]
        v = self.visit([category, self.items, []], [decision("wait"), OPEN, HOME])
        scan(v)
        self.assertEqual(list(v.menu.call_args_list[0].kwargs["options"]), ["observe"])
        self.assertEqual([c.kwargs["phase"] for c in v.menu.call_args_list],
                         ["event_list", "event_list", "difficulty"])
        self.assertEqual([(q.jp, q.stp) for q in event_quests(v.activities)], [(NAME, 24), (NAME, 60)])
        self.assertIn(call("event_list", "collab", "difficulty"), v.memory.record.call_args_list)
        self.assertEqual(len(v.phone.actions), 2)
        self.assertEqual(v.scan_error, "")

    def test_direct_difficulty_rejects_changed_period_and_role(self):
        now = datetime.now(JST)
        changed = f"{now-timedelta(days=1):%m/%d%H:%M}～{now+timedelta(days=2):%m/%d%H:%M}まで"
        v = self.visit([self.items, [text(changed, 125, 211)]], [OPEN, HOME])
        with self.assertRaisesRegex(Unrecognized, "日期"):
            scan(v)
        self.assertFalse(v.activities["keys"])
        self.assertEqual(len(v.phone.actions), 1)
        v = self.visit([self.items, []], [OPEN, HOME])
        v.identity.owns.side_effect = [True, False]
        with self.assertRaises(UnsafeMenu):
            scan(v)
        self.assertFalse(v.activities["keys"])
        self.assertEqual(len(v.phone.actions), 1)

    def test_banner_move_or_replacement_between_prediction_and_input_prevents_tap(self):
        for after in (list(banner(NAME, 460)), list(banner("三国志"))):
            v = self.visit([(self.items, after)], [OPEN])
            with self.assertRaises(Unrecognized):
                scan(v)
            self.assertEqual(v.phone.actions, [])

    def test_changed_target_pixels_veto_input_even_if_text_still_matches(self):
        v = self.visit([self.items], [OPEN])
        before, after = screen(), screen()
        after[681:709, 235:283] = 240
        v.phone = Phone(before, after)
        with self.assertRaisesRegex(Unrecognized, "已變更"):
            scan(v)
        self.assertFalse(v.phone.actions)

    def test_duplicate_banner_is_never_a_target(self):
        v = self.visit([[*self.items, *banner(NAME, 415)]], [HOME])
        scan(v)
        self.assertEqual(v.open_special.call_count, 1)
        self.assertEqual(v.phone.actions, [(2, dict(op="tap", x=92, y=2272))])
        self.assertEqual([r["status"] for r in v.activities["rows"]], ["unverified"])
        self.assertTrue(v.scan_error)

    def test_navigation_toggle_disables_direct_tiers_and_scroll(self):
        v = self.visit([self.items, []], [OPEN, HOME])
        with patch.dict("os.environ", DRAPO_MENU_NAVIGATION="off"), self.assertRaises(Unrecognized):
            scan(v)
        self.assertEqual(list(v.menu.call_args_list[0].kwargs["options"]), ["collab"])
        self.assertFalse(v.activities["keys"])

    def test_fresh_veto_read_cannot_extend_model_target_age_in_input_queue(self):
        v = self.visit([self.items], [OPEN])
        now = 1

        def propose(*args, **kwargs):
            nonlocal now
            now = 18
            return OPEN

        def delayed(action, *, frame, before_input):
            nonlocal now
            now = 22
            before_input()
            self.fail("stale tap")

        v.menu.side_effect = propose
        v.phone.act = Mock(side_effect=delayed)
        with patch("time.monotonic", side_effect=lambda: now), \
                patch("portal.vmos_scan.monotonic", side_effect=lambda: now), self.assertRaises(Unrecognized):
            scan(v)
        v.phone.act.assert_called_once()

    def test_stale_first_observation_preserves_old_scan_and_never_sends_input(self):
        v = self.visit([self.items], [OPEN])
        v.activities = old = {"keys": ["old"], "events": {"old": {}}}
        with patch("portal.vmos_scan.monotonic", side_effect=[0, 1, 2, 25]), \
                patch("portal.sync.time.monotonic", return_value=1), self.assertRaises(Unrecognized):
            scan(v)
        self.assertIs(v.activities, old)
        self.assertFalse(v.phone.actions)

    def test_tier_scroll_reads_beyond_first_six_deduplicating_overlapping_levels(self):
        def window(levels):
            rows = []
            for index, level in enumerate(levels):
                y = 280 + 113 * index
                rows.extend([text(NAME + "【" + level + "】", 274, y),
                             text("STP最大24消費全3戦", 277, y + 49)])
            return rows

        levels = ["初級", "上級", "鬼級", "竜級", "神級", "竜王級", "真竜王級", "超竜皇級"]
        self.tiers.side_effect = [window(levels[:6])] * 2 + [window(levels[4:])] * 2
        v = self.visit([self.items, [], []], [OPEN, SCROLL, HOME])
        scan(v)
        self.assertEqual([q.difficulty for q in event_quests(v.activities)], levels)
        self.assertEqual([a["op"] for _, a in v.phone.actions], ["tap", "swipe", "tap"])
        self.assertEqual(v.scan_error, "")
        self.assertIn(call("difficulty", "scroll", "difficulty"), v.memory.record.call_args_list)

    def test_stalled_scroll_neither_repeats_nor_creates_a_learned_transition(self):
        v = self.visit([self.items, [], []], [OPEN, SCROLL, HOME])
        scan(v)
        self.assertNotIn("scroll", v.menu.call_args.kwargs["options"])
        self.assertNotIn(call("difficulty", "scroll", "difficulty"), v.memory.record.call_args_list)
        self.assertEqual(len(v.activities["keys"]), 2)
        self.assertEqual(len(v.phone.actions), 3)
        self.assertTrue(v.scan_error)

    def test_price_conflict_between_frames_or_overlapping_windows_quarantines_only_that_tier(self):
        changed = [TIERS[0], dict(TIERS[1], text="STP最大60消費全3戦"), *TIERS[2:]]
        for prices, actions in (([TIERS, changed], [HOME]), ([TIERS, TIERS, changed, changed], [SCROLL, HOME])):
            self.tiers.side_effect = prices
            v = self.visit([self.items, *([[]] * len(actions))], [OPEN, *actions])
            scan(v)
            self.assertEqual([(q.difficulty, q.stp) for q in event_quests(v.activities)], [("上級", 60)])
            self.assertTrue(v.scan_error)

    def test_cannot_swipe_a_control_outside_the_verified_list(self):
        outside = Decision("scroll", .99, .99, Box(0, .15, .23, .75, .99))
        v = self.visit([self.items], [outside])
        with self.assertRaisesRegex(Unrecognized, "不一致"):
            scan(v)
        self.assertFalse(v.phone.actions)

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

    def test_locked_levels_are_reported_without_making_them_playable(self):
        gates = [text("解放条件難易度★8を解除", 264, 583), text("解放条件難易度★9を解除", 264, 702)]
        v = self.visit([self.items, gates], [OPEN, HOME])
        scan(v)
        self.assertEqual(v.activities["rows"][0]["locked"], [8, 9])
        self.assertEqual([q.difficulty for q in event_quests(v.activities)], ["初級", "上級"])
        self.assertEqual(len(v.phone.actions), 2)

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


class RepeatScan(TestCase):
    def test_grey_special_notice_category_moved_banner_and_price_change_across_jobs(self):
        role = Tenant.objects.create(name="Hero", signature=b"test", provider="vmos",
                                     handover={"vmos": {"installed_code": 72}})
        notice_rows = [text("お知らせ", 160, 158), text("閉じる", 228, 734)]
        category_rows = [text("期間限定イベント", 228, 734)]
        notice, category = screen(banner=112), screen(banner=35)
        notice[240:480, 82:465] = 213
        for image in (notice, category):
            image[720:768:2, 208:340] = 220
        box = Box(.4, .6, .6, .64, .99)
        proposals = [RecoveryDecision("notice", .99, 1, box, expected="category"),
                     RecoveryDecision("category", .99, 1, box), decision("resume")]
        recover = self.enterContext(patch("drapo.vision_agent.recover", side_effect=proposals))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        self.enterContext(patch("portal.menu_session.recognize", return_value=[]))
        self.enterContext(patch("portal.vmos_visit.banner_rows", return_value=[]))
        self.enterContext(patch("portal.vmos_visit.detail_rows", return_value=[]))
        self.enterContext(patch("portal.vmos_unknown.recognize", side_effect=lambda image:
                                notice_rows if image[300, 110, 0] == 213 else category_rows))
        changed = [TIERS[0], dict(TIERS[1], text="STP最大55消費全3戦"), *TIERS[2:]]
        for number, y in enumerate((770, 555), 1):
            v = VmosVisit(Mock(), Mock(), events_only=True)
            enabled = screen()
            enabled[940:980:3, 180:355] = 220
            initial = number == 1
            v.phone = Phone(screen(), enabled, enabled, *([notice] * (3 if initial else 2)), category, category,
                            *[screen() for _ in range(6 if initial else 5)])
            v.sequence, v.guard = None, Event()
            v.pause, v.runner, v.rental, v.memory = Mock(), Mock(), Mock(), Memory(role, {})
            v.identity.owns.return_value = True
            rows = [*[notice_rows] * (2 if initial else 1), category_rows,
                    *[list(banner(NAME, y))] * (3 if initial else 2), [], []]
            jev = [decision("home"), decision("wait"), decision("special", (259, 963)),
                   *[decision("unknown")] * int(initial), decision("collab", (259, y-75)), HOME, decision("home")]
            with (patch("portal.vmos_visit.read_menu", side_effect=jev),
                  patch("portal.vmos_scan.recognize", side_effect=rows),
                  patch("portal.vmos_visit.difficulty_rows", side_effect=[TIERS, TIERS if number == 1 else changed])):
                self.assertEqual(v.session(), 1)
            self.assertTrue(v.scan_home)
            self.assertEqual(recover.call_count, 3)  # Two tools and a handoff, none after restarting.
            self.assertEqual(len(v.phone.actions), 5)
            self.assertEqual(v.phone.actions[3][1], dict(op="tap", x=518, y=2*(y-75)))
            levels = [(q.difficulty, q.stp) for q in event_quests(v.activities)]
            self.assertEqual(levels, [("初級", 24), ("上級", 60)] if number == 1 else [("上級", 60)])
            self.assertEqual(bool(v.scan_error), number == 2)
            v.memory.flush()
            self.assertFalse(role.transitions.filter(action="special").exists())
            learned = role.transitions.filter(action__in=["notice", "category"])
            self.assertCountEqual(learned.values_list("action", "successor", "success_count"),
                                  [("notice", "category", number), ("category", "event_list", number)])
