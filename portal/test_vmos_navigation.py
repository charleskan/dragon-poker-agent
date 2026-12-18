"""V08 navigation with synthetic frames and a local, sequence-checked handset."""
from datetime import datetime, timedelta
from threading import Event
from unittest.mock import Mock, call, patch

from django.test import SimpleTestCase
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.discovery import listing as read_list
from drapo.registration import JST, Unrecognized
from drapo.semantic import Router
from .cloud_vision import event_quests
from .cloud_visit import CloudVisit
from .menus import Menu, UnsafeMenu
from .test_event_scan import banner
from .vmos_panels import feature
from .vmos_route import MENU_MAX_AGE, NavigationIncomplete
from .vmos_visit import StaleTap, VmosVisit, event_menu


def screen(*, home=False, role=1, banner=0):
    image = np.zeros((1200, 540, 3), np.uint8)
    image[43, 18] = role
    image[510:680] = banner
    image[950, 35] = int(home)
    image[1130:1163, 11:77] = (155, 88, 90)
    image[1130:1163, 11:77:3] = 240
    return image


def row(text, x=100, y=312, w=220):
    return dict(text=text, x=x, y=y, w=w, h=20, confidence=.98)


def detail(*, red=True):
    image = screen()
    if red:
        image[465:535, 93:447, 2] = 180
    return image


class Phone:
    def __init__(self, *frames):
        self.frames = iter(frames)
        self.seq = 0
        self.actions = []

    def check_game(self):
        pass

    def observe(self):
        self.seq += 1
        return Frame(next(self.frames), PACKAGE, 1080, 2400, self.seq)

    def act(self, action, *, frame, before_input):
        before_input()
        self.actions.append((frame.seq, action))
        self.seq += 1
        return {"seq": self.seq}


class V08Navigation(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        self.enterContext(patch("portal.vmos_visit._HOME_ICON", feature(screen()[1130:1163, 11:77])))
        self.enterContext(patch("portal.vmos_visit.seen", side_effect=lambda im, cue:
                                cue == "home" and im[950, 35, 0] or cue == "notice" and im[400, 99, 0]))
        self.ocr = self.enterContext(patch("portal.vmos_visit.recognize", return_value=[row("チャレンジダンジョン")]))

    def visit(self, *frames):
        visit = VmosVisit(Mock(), Mock(), events_only=True)
        visit.phone, visit.sequence, visit.guard = Phone(*frames), None, Event()
        visit.identity.owns.side_effect = lambda im: im[43, 18, 0] == 1
        visit.memory, visit.rental, visit.pause = Mock(), Mock(), Mock()
        return visit

    def test_scan_reuses_home_pair_despite_changing_banner_and_returns_to_same_role(self):
        visit = self.visit(screen(home=True), screen(home=True, banner=185), screen(), screen(),
                           screen(home=True), screen(home=True, banner=180))
        self.assertEqual(visit.session(), 1)
        self.assertTrue(visit.scan_home)
        self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=532, y=1932)),
                                               (5, dict(op="tap", x=88, y=2290))])
        self.assertEqual(visit.phone.seq, 8)
        self.assertEqual(visit.memory.record.call_args_list, [
            call("home", "special", "event_list"), call("event_list", "home", "home"),
        ])
        visit.memory.inspect.assert_not_called()
        self.assertEqual(self.ocr.call_count, 1)
        visit.open_special()
        self.assertEqual(visit.phone.actions[-1][0], 8)
        with self.assertRaises(Unrecognized):
            visit.open_special()
        self.assertEqual(len(visit.phone.actions), 3)

    def test_scan_reads_three_banners_and_opens_only_the_verified_event(self):
        other = row("チャレンジダンジョン", y=354)
        listing = [other, row("タワーダンジョン", y=497), *banner("魔法祭", 787)]
        entry = [row("魔法祭", 261, 210, 178), row("コラボダンジョンへ", 89, 490, 362)]
        tiers = [row("魔法祭【初級】", 274, 284), row("STP最大24消費全3戦", 277, 333),
                 row("魔法祭【上級】", 274, 399), row("STP最大60消費全3戦", 277, 448)]
        self.ocr.side_effect = [listing, listing, entry, entry, []]
        visit = self.visit(screen(home=True), screen(home=True), screen(), screen(banner=105),
                           detail(), detail(), screen(), screen(), screen(home=True), screen(home=True))
        visit.runner = Mock()
        visit.memory.inspect.side_effect = AssertionError("local event controls do not require a model")
        with patch("portal.vmos_visit.difficulty_rows", return_value=tiers) as read_tiers:
            self.assertEqual(visit.session(), 1)
        read_tiers.assert_called_once()
        self.assertTrue(visit.scan_home)
        self.assertEqual(visit.scan_error, "")
        self.assertEqual(len(visit.activities["rows"]), 3)
        self.assertEqual([(q.difficulty, q.stp) for q in event_quests(visit.activities)],
                         [("初級", 24), ("上級", 60)])
        self.assertEqual(visit.phone.actions, [
            (2, dict(op="tap", x=532, y=1932)), (5, dict(op="tap", x=540, y=1382)),
            (8, dict(op="tap", x=540, y=1000)), (11, dict(op="tap", x=88, y=2290)),
        ])
        self.assertEqual(visit.memory.record.call_args_list, [
            call("home", "special", "event_list"), call("event_list", "collab", "collab"),
            call("collab", "difficulty", "difficulty"), call("difficulty", "home", "home"),
        ])
        visit.memory.inspect.assert_not_called()
        visit.runner.screen_log.failure.assert_not_called()

    def test_changed_name_expiry_or_duplicate_on_second_read_cannot_open_banner(self):
        first = list(banner("魔法祭"))
        now = datetime.now(JST)
        newer = f"{now-timedelta(days=1):%m/%d%H:%M}～{now+timedelta(days=2):%m/%d%H:%M}まで"
        for second in [list(banner("新魔法祭")), [first[0], dict(first[1], text=newer)],
                       [*first, *banner("魔法祭", 475)]]:
            self.ocr.side_effect = [first, second]
            visit = self.visit(screen(home=True), screen(home=True), screen(), screen())
            visit.runner = Mock()
            visit._menu_preview = Mock()
            visit.session()
            self.assertFalse(visit.scan_home)
            self.assertFalse(visit.activities["keys"])
            self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=532, y=1932))])
            visit.memory.record.assert_not_called()
            visit.memory.inspect.assert_not_called()
            visit._menu_preview.assert_not_called()
            visit.runner.screen_log.failure.assert_called_once_with("event_list", "menu_changed")

    def test_stale_banner_or_detail_without_a_verified_banner_cannot_move(self):
        self.ocr.side_effect = [list(banner("魔法祭")), [row("魔法祭", y=145), row("ダンジョンへ", 155, 490, 230)]]
        visit = self.visit(screen(), detail())
        visit.scan_stage = "event_list"
        frame, labels = visit.screen()
        item, = read_list(labels.clear, datetime.now(JST))
        link = labels.event(item["title"], item["until"], "")
        frame.captured -= MENU_MAX_AGE + 1
        with self.assertRaises(Unrecognized):
            visit.move_verified(frame, link)
        visit.scan_stage = "collab"
        frame, labels = visit.screen()
        link = labels.event(item["title"], item["until"], "")
        with self.assertRaises(Unrecognized):
            visit.move_verified(frame, link)
        self.assertFalse(visit.phone.actions)
        visit.memory.inspect.assert_not_called()

    def test_local_event_path_cannot_select_a_tier_or_replace_inventory_checks(self):
        visit = self.visit()
        frame = Frame(screen(), PACKAGE, 1080, 2400, 1)
        inventory = Menu("home", "cards", (225, 1145), (), ("cards",))
        with patch.object(CloudVisit, "move_verified") as general:
            visit.move_verified(frame, inventory)
            visit.scan_stage = "difficulty"
            with self.assertRaises(Unrecognized):
                visit.move_verified(frame, Menu("difficulty", "depart", (280, 290), (), ("depart",)))
        general.assert_called_once_with(frame, inventory)
        self.assertFalse(visit.phone.actions)

    def test_changed_position_rechecks_home_control_instead_of_following_moving_banner(self):
        original = list(banner("魔法祭"))
        moved = [dict(r, y=r["y"] + 12) for r in original]
        self.ocr.side_effect = [original, moved]
        visit = self.visit(screen(home=True), screen(home=True), screen(), screen(),
                           screen(), screen(home=True), screen(home=True))
        visit.runner = Mock()
        visit._menu_preview = Mock()
        visit.session()
        self.assertTrue(visit.scan_home)
        self.assertNotIn("未能確認已返回", visit.scan_error)
        self.assertFalse(visit.activities["keys"])
        self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=532, y=1932)),
                                               (6, dict(op="tap", x=88, y=2290))])
        visit._menu_preview.assert_not_called()
        visit.runner.screen_log.failure.assert_called_once_with("event_list", "menu_changed")

    def test_detail_needs_same_title_button_and_red_region_on_both_frames(self):
        listing = list(banner("魔法祭"))
        heading, button = row("魔法祭", y=145), row("ダンジョンへ", 155, 490, 230)
        first = [heading, button]
        for second, red, returns in (([dict(heading, text="新魔法祭"), button], True, False),
                                     ([dict(heading, x=121), button], True, True),
                                     ([heading, dict(button, y=501)], True, True),
                                     ([heading, button, button], True, True), (first, False, True)):
            self.ocr.side_effect = [listing, listing, first, second]
            visit = self.visit(screen(home=True), screen(home=True), screen(), screen(),
                               detail(), detail(red=red), detail(red=red), screen(home=True), screen(home=True))
            visit.session()
            self.assertEqual(visit.scan_home, returns)
            self.assertFalse(visit.activities["keys"])
            expected = [(2, dict(op="tap", x=532, y=1932)), (5, dict(op="tap", x=540, y=1348))]
            if returns:
                expected.append((9, dict(op="tap", x=88, y=2290)))
                visit.memory.record.assert_called_with("collab", "home", "home")
            else:
                visit.memory.record.assert_called_once_with("home", "special", "event_list")
            self.assertEqual(visit.phone.actions, expected)

    def test_role_change_or_sensitive_second_frame_never_triggers_recovery(self):
        listing = list(banner("魔法祭"))
        form = screen()
        form[450:480, 100:430] = 255
        for follow, rows in ((screen(role=2), listing), (screen(), [*listing, row("購入")]), (form, [])):
            self.ocr.side_effect = [listing, rows]
            visit = self.visit(screen(home=True), screen(home=True), screen(), follow)
            with self.assertRaises(UnsafeMenu):
                visit.session()
            self.assertEqual(len(visit.phone.actions), 1)

    def test_missing_footer_or_overlay_vetoes_the_banner(self):
        listing = list(banner("魔法祭"))
        hidden, overlay = screen(), screen()
        hidden[1130:1163, 11:77] = 0
        overlay[400, 99] = 1
        for follow in (hidden, overlay):
            self.ocr.side_effect = [listing, listing]
            visit = self.visit(screen(home=True), screen(home=True), screen(), follow)
            visit.session()
            self.assertFalse(visit.scan_home)
            self.assertEqual(len(visit.phone.actions), 1)

    def test_unacknowledged_event_tap_never_retries_or_sends_home(self):
        listing = list(banner("魔法祭"))
        entry = [row("魔法祭", y=145), row("ダンジョンへ", 155, 490, 230)]
        for missing in (2, 3):
            self.ocr.side_effect = [listing, listing, entry, entry]
            visit = self.visit(screen(home=True), screen(home=True), screen(), screen(), detail(), detail())
            visit.runner = Mock()
            visit._menu_preview = Mock()
            send = visit.phone.act

            def lost_reply(*args, **kwargs):
                reply = send(*args, **kwargs)
                return None if len(visit.phone.actions) == missing else reply

            visit.phone.act = lost_reply
            with self.assertRaisesRegex(UnsafeMenu, "沒有重送"):
                visit.session()
            self.assertEqual(len(visit.phone.actions), missing)
            self.assertEqual(visit.memory.record.call_count, missing - 1)
            self.assertFalse(visit.scan_home)
            visit._menu_preview.assert_not_called()
            visit.runner.screen_log.failure.assert_called_once_with(visit.scan_stage, "unconfirmed_input")

    def test_second_read_that_expires_in_the_input_queue_cannot_authorize_a_tap(self):
        listing = list(banner("魔法祭"))
        self.ocr.side_effect = [listing, listing]
        visit = self.visit(screen(home=True), screen(home=True), screen(), screen())
        send = visit.phone.act

        def queued(action, *, frame, before_input):
            if frame.seq == 5:
                frame.captured -= MENU_MAX_AGE + 1
            return send(action, frame=frame, before_input=before_input)

        visit.phone.act = Mock(side_effect=queued)
        visit.session()
        self.assertEqual(visit.phone.act.call_count, 2)
        self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=532, y=1932))])
        self.assertFalse(visit.scan_home)

    def test_slow_event_scan_uses_the_same_window_for_both_reads_and_input(self):
        visit = self.visit(screen(), screen())
        visit.router = Router()
        visit.router.window = visit.window
        visit.scan_stage = "event_list"
        listing = list(banner("魔法祭"))
        now = 0

        def read(image):
            nonlocal now
            now += 12
            return listing

        self.ocr.side_effect = read
        with patch("time.monotonic", side_effect=lambda: now):
            frame, labels = visit.screen()
            item, = read_list(labels.clear, datetime.now(JST))
            visit.move_verified(frame, labels.event(item["title"], item["until"], ""))
        self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=540, y=1348))])

    def test_event_closes_while_queued_even_when_the_frame_is_current(self):
        visit = self.visit(screen(), screen())
        visit.scan_stage = "event_list"
        self.ocr.return_value = list(banner("魔法祭"))
        frame, labels = visit.screen()
        item, = read_list(labels.clear, datetime.now(JST))
        send = visit.phone.act

        def queued(action, *, frame, before_input):
            with patch("portal.vmos_visit.datetime") as clock:
                clock.now.return_value = datetime.fromisoformat(item["until"])
                return send(action, frame=frame, before_input=before_input)

        visit.phone.act = queued
        with self.assertRaisesRegex(Unrecognized, "活動已結束"):
            visit.move_verified(frame, labels.event(item["title"], item["until"], ""))
        self.assertFalse(visit.phone.actions)

    def test_inventory_uses_navigation_age_for_scroll_and_rechecks_before_input(self):
        visit = self.visit(screen(), screen())
        menu = Menu("deck", "scroll", None, (), ("deck",))
        frame = visit.capture()
        frame.captured -= 12
        visit.verify = Mock(return_value=(frame, None))
        visit.move_verified(frame, menu)
        self.assertEqual(visit.phone.actions[0][1]["op"], "swipe")
        frame = visit.capture()
        visit.verify.return_value = frame, None

        def delayed(action, *, frame, before_input):
            frame.captured -= MENU_MAX_AGE + 1
            before_input()
            self.fail("expired scroll")

        visit.phone.act = delayed
        with self.assertRaises(StaleTap):
            visit.move_verified(frame, menu)
        visit.memory.acknowledge.assert_called_once()

    def test_home_rejects_modal_input_role_and_stale_frame(self):
        modal, form = screen(home=True), screen(home=True)
        modal[400, 99] = 1
        form[450:480, 100:430] = 255
        for second in (modal, form, screen(home=True, role=2), screen()):
            visit = self.visit(screen(home=True), second)
            with self.assertRaises(Unrecognized):
                visit.login()
            self.assertFalse(visit.phone.actions)
        visit = self.visit(screen(home=True), screen(home=True), screen())
        visit.login()
        visit.capture()
        with self.assertRaises(Unrecognized):
            visit.open_special()
        self.assertFalse(visit.phone.actions)
        self.ocr.assert_not_called()

    def test_post_inventory_home_uses_the_observed_frame_and_one_followup(self):
        visit = self.visit(screen(home=True), screen(home=True, banner=165))
        first, labels = visit.screen()
        visit.confirm_home(first, labels)
        visit.open_special()
        self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=532, y=1932))])
        visit.memory.observe.assert_called_once_with("home")
        visit.memory.inspect.assert_not_called()
        self.ocr.assert_not_called()

    def test_interrupted_visit_requires_a_recognized_event_page_and_visible_home_button(self):
        self.assertEqual(event_menu(screen()), "event_list")
        self.ocr.return_value = [row("魔法祭【初級】", 277, 267)]
        self.assertEqual(event_menu(screen()), "difficulty")
        detail = screen()
        detail[335:385, 93:447, 2] = 180
        self.ocr.return_value = [row("魔法祭", y=145), row("ダンジョンへ", 155, 350, 230)]
        self.assertEqual(event_menu(detail), "collab")
        detail[1130:1163, 11:77] = 0
        self.assertIsNone(event_menu(detail))
        self.assertIsNone(event_menu(screen()))
        self.ocr.return_value = list(banner("魔法祭"))
        self.assertEqual(event_menu(screen()), "event_list")
        for rows in ([], [row("通常ダンジョン")], [row("魔法祭【初級】", 20, 20)],
                     [row("ランキング最高級】", 277, 284)]):
            self.ocr.return_value = rows
            self.assertIsNone(event_menu(screen()))
        self.ocr.return_value = [row("購入")]
        with self.assertRaises(UnsafeMenu):
            event_menu(screen())
        self.ocr.side_effect = Unrecognized("timeout")
        self.assertIsNone(event_menu(screen()))

    def test_interrupted_menu_skips_event_readers_and_taps_once_at_incident_age(self):
        first = screen()
        for y in (600, 786, 972):
            first[y:y+14, 144:396] = 255
            first[y:y+14, 150:396:9] = 0
        self.ocr.return_value = [dict(row("p@"), confidence=.01)]
        visit = self.visit(first, first.copy(), screen(home=True), screen(home=True))
        send = visit.phone.act

        def delayed(action, *, frame, before_input):
            frame.captured -= 11.855
            return send(action, frame=frame, before_input=before_input)

        visit.phone.act = delayed
        with (patch("portal.vmos_visit._event_labels", side_effect=AssertionError("scanned event data")),
              patch("portal.vmos_unknown.consult", side_effect=AssertionError("known menu"))):
            visit.login()
        self.ocr.assert_called_once()
        self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=88, y=2290))])
        visit.memory.record.assert_called_once_with("event_list", "home", "home")

    def test_white_separators_and_home_alone_do_not_identify_an_activity_list(self):
        first = screen()
        for y in (600, 786, 972):
            first[y:y+14, 144:396] = 255
        self.ocr.return_value = []
        self.assertIsNone(event_menu(first))

    def test_interrupted_menu_noise_does_not_prevent_return(self):
        self.ocr.return_value = [row("チャレンジダンジョン"), dict(row("p@"), confidence=.01)]
        visit = self.visit(screen(), screen(), screen(home=True), screen(home=True))
        visit.login()
        self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=88, y=2290))])
        visit.memory.record.assert_called_once_with("event_list", "home", "home")

    def test_interrupted_page_change_keeps_only_the_current_game_frame(self):
        visit = self.visit(screen(), screen(banner=184))
        visit.runner = Mock()
        visit.phone.cmd = Mock(return_value=b"mInputShown=false")
        with patch("portal.cloud_visit.recognize", return_value=[row("@abc")]), self.assertRaises(NavigationIncomplete):
            visit.login()
        failure = visit.runner.screen_log.failure
        failure.assert_called_once()
        self.assertEqual(failure.call_args.args, ("return_home", "menu_changed"))
        self.assertEqual(failure.call_args.kwargs["image"][600, 0, 0], 184)
        self.assertFalse(visit.phone.actions)

    def test_unknown_event_before_home_uses_only_passive_advice_and_one_fresh_read(self):
        self.ocr.return_value = [row("???")]
        visit = self.visit(screen(), screen(banner=100), screen(banner=140))
        visit.runner = Mock()
        visit.phone.cmd = Mock(return_value=b"mInputShown=false")
        with (patch("portal.vmos_unknown.recognize", return_value=[row("p@")]),
              patch("portal.cloud_visit.recognize", return_value=[row("@abc")]),
              patch("portal.vmos_unknown.observe_menu", return_value="stable") as observe,
              patch("portal.vmos_fallback.decide") as login,
              self.assertRaises(NavigationIncomplete)):
            visit.login()
        login.assert_not_called()
        observe.assert_called_once()
        self.assertFalse(observe.call_args.args[1][:71, :137].any())
        self.assertEqual(visit.runner.screen_log.unknown.call_args.kwargs["image"][600, 0, 0], 100)
        self.assertEqual(visit.runner.screen_log.failure.call_args.kwargs["image"][600, 0, 0], 140)
        self.assertFalse(visit.phone.actions)

    def test_payment_in_interrupted_event_history_cannot_release_the_device_or_send_an_image(self):
        self.ocr.return_value = [row("???")]
        visit = self.visit(screen(), screen(banner=100))
        visit.runner = Mock()
        visit.phone.cmd = Mock(return_value=b"mInputShown=false")
        with (patch("portal.vmos_unknown.recognize", return_value=[row("竜石を1個消費しますか")]),
              patch("portal.vmos_unknown.observe_menu") as observe, self.assertRaises(UnsafeMenu)):
            visit.login()
        visit.runner.screen_log.unknown.assert_called_once_with("return_home", image=None)
        observe.assert_not_called()
        self.assertFalse(visit.phone.actions)

    def test_expired_return_home_ends_only_the_owned_visit_before_input(self):
        def expire(action, *, frame, before_input):
            frame.captured -= MENU_MAX_AGE + 1
            before_input()
            self.fail("expired Home tap")

        visit = self.visit(screen(), screen())
        visit.phone.act = expire
        visit.runner = Mock()
        visit._menu_preview = Mock()
        with self.assertRaises(NavigationIncomplete):
            visit.login()
        visit._menu_preview.assert_not_called()
        failure = visit.runner.screen_log.failure
        failure.assert_called_once()
        self.assertEqual(failure.call_args.args, ("return_home", "stale"))
        self.assertGreaterEqual(failure.call_args.kwargs["elapsed_ms"], MENU_MAX_AGE * 1000)
        self.assertNotIn("image", failure.call_args.kwargs)
        visit.memory.record.assert_not_called()
        self.assertFalse(visit.phone.actions)

        visit = self.visit(screen(), screen())
        visit.phone.act = expire
        visit.enrol = Event()
        with self.assertRaises(StaleTap):
            visit.return_from_menu(visit.capture())

        visit = self.visit(screen(), screen())
        visit.phone.act = Mock(return_value=None)
        with self.assertRaises(UnsafeMenu):
            visit.login()
        visit.phone.act.assert_called_once()

    def test_recovery_requires_two_matching_pages_before_returning_home(self):
        visit = self.visit(screen(), screen(), screen(home=True), screen(home=True))
        visit.login()
        self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=88, y=2290))])
        visit = self.visit(screen(), screen(), screen(home=True), screen(home=True, role=2))
        with self.assertRaises(UnsafeMenu):
            visit.login()
        visit.memory.record.assert_not_called()
        overlay = screen()
        overlay[400, 99] = 1
        visit = self.visit(screen(), overlay)
        with self.assertRaises(Unrecognized):
            visit.login()
        self.assertFalse(visit.phone.actions)

    def test_missing_footer_or_changed_page_does_not_repeat_a_tap(self):
        hidden = screen()
        hidden[1130:1163, 11:77] = 0
        for follow in (hidden, screen(home=True)):
            visit = self.visit(screen(home=True), screen(home=True), screen(), follow)
            visit.session()
            self.assertEqual(len(visit.phone.actions), 1)
            self.assertFalse(visit.scan_home)
            self.assertEqual(visit.scan_stage, "return_home")

    def test_role_changes_and_missing_acknowledgement_stop_the_visit(self):
        for steps, count in (([screen(role=2)], 1), ([screen(), screen(home=True), screen(home=True, role=2)], 2)):
            visit = self.visit(screen(home=True), screen(home=True), screen(), *steps)
            with self.assertRaises(UnsafeMenu):
                visit.session()
            self.assertEqual(len(visit.phone.actions), count)
            self.assertEqual(visit.memory.record.call_count, count - 1)
            self.assertFalse(visit.scan_home)
        visit = self.visit(screen(home=True), screen(home=True))
        visit.phone.act = Mock(return_value=None)
        with self.assertRaisesRegex(UnsafeMenu, "沒有重送"):
            visit.session()
        visit.phone.act.assert_called_once()
        visit.memory.record.assert_not_called()
