"""Bound VMOS navigation through Jev decisions, with no handset or network."""
from itertools import repeat
from threading import Event
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.jev import Box, Decision
from drapo.registration import Unrecognized
from .menu_session import STEP_LIMIT
from .menus import UnsafeMenu
from .vmos_route import MENU_MAX_AGE, NavigationIncomplete
from .vmos_visit import VmosVisit


def screen(*, role=1, banner=0):
    image = np.zeros((1200, 540, 3), np.uint8)
    image[43, 18] = role
    image[510:680] = banner
    image[850:1000:4] = 44
    image[1080:1160:4] = 44
    return image


def decision(choice, point=None):
    """A model answer centered on a point in the normalized 540 x 1200 screen."""
    box = None
    if point is not None:
        x, y = point
        box = Box((x-24)/540, (y-14)/1200, (x+24)/540, (y+14)/1200, .99)
    return Decision(choice, .99, 0 if choice in ("wait", "stop") else .99, box)


class Phone:
    def __init__(self, *frames):
        self.frames = iter(frames)
        self.seq = 0
        self.actions = []
        self.cmd = Mock(return_value=b"mInputShown=false")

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
        self.enterContext(patch("portal.menu_session.recognize", return_value=[]))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        self.read = self.enterContext(patch("portal.vmos_visit.read_menu"))
        self.now = 0
        self.enterContext(patch("time.monotonic", side_effect=lambda: self.now))

    def pause(self, seconds):
        self.now += seconds
        self.assertLessEqual(self.now, STEP_LIMIT + 2)

    def visit(self, *frames):
        visit = VmosVisit(Mock(), Mock(), events_only=True)
        visit.phone, visit.sequence, visit.guard = Phone(*frames), None, Event()
        visit.identity.owns.side_effect = lambda im: im[43, 18, 0] == 1
        visit.memory, visit.rental, visit.runner = Mock(), Mock(), Mock()
        visit.pause = self.pause
        return visit

    def test_one_home_observation_completes_login_without_checking_special(self):
        visit = self.visit(screen())
        self.read.return_value = decision("home")
        visit.login()
        self.read.assert_called_once()
        options = self.read.call_args.kwargs["options"]
        self.assertEqual(set(options), {"home", "event_list", "collab", "difficulty", "dungeon", "cards"})
        self.assertIsNone(options["home"][1])
        self.assertTrue(all(target for cue, (_, target) in options.items() if cue != "home"))
        self.assertIs(visit.images[0], self.read.call_args.args[0])
        self.assertEqual(visit.phone.seq, 1)
        self.assertFalse(visit.phone.actions)
        visit.memory.record.assert_not_called()

    def test_wait_then_one_home_tap_is_learned_only_after_fresh_confirmation(self):
        visit = self.visit(screen(), screen(), screen(), screen(), screen(banner=120))

        def reads():
            yield decision("wait")
            yield decision("collab", (59, 1117))
            yield decision("wait")
            visit.memory.record.assert_not_called()
            yield decision("home")

        self.read.side_effect = reads()
        visit.login()
        self.assertEqual(visit.phone.actions, [(3, dict(op="tap", x=118, y=2234))])
        self.assertEqual(visit.images[0][600, 0, 0], 120)
        visit.memory.record.assert_called_once_with("collab", "home", "home")
        self.assertEqual(self.read.call_args.kwargs["last_action"], "home")
        self.assertEqual(set(self.read.call_args.kwargs["options"]), {"home"})

    def test_return_that_stays_unknown_does_not_repeat_or_learn(self):
        visit = self.visit(screen(), screen(), screen(), screen())
        self.read.side_effect = [decision("event_list", (49, 1120)), decision("unknown"), decision("unknown")]
        with patch("portal.vmos_unknown.recover", return_value=decision("unknown")), self.assertRaises(NavigationIncomplete):
            visit.login()
        self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=98, y=2240))])
        visit.memory.record.assert_not_called()

    def test_missing_acknowledgment_never_repeats_or_confirms_a_return(self):
        visit = self.visit(screen(), screen())
        self.read.return_value = decision("difficulty", (50, 1106))
        visit.phone.act = Mock(return_value={"seq": 1})
        with self.assertRaises(UnsafeMenu):
            visit.login()
        visit.phone.act.assert_called_once()
        self.read.assert_called_once()
        visit.memory.record.assert_not_called()

    def test_home_tap_expiring_in_queue_ends_only_the_owned_visit(self):
        visit = self.visit(screen(), screen())
        self.read.return_value = decision("event_list", (56, 1117))

        def queued(action, *, frame, before_input):
            self.pause(MENU_MAX_AGE + 1)
            before_input()
            self.fail("expired Home tap")

        visit.phone.act = Mock(side_effect=queued)
        with self.assertRaises(NavigationIncomplete):
            visit.login()
        visit.phone.act.assert_called_once()
        visit.runner.screen_log.failure.assert_called_once_with(
            "return_home", "stale", elapsed_ms=(MENU_MAX_AGE + 1) * 1000)
        visit.memory.record.assert_not_called()

    def test_special_uses_the_current_home_then_waits_for_a_new_target(self):
        visit = self.visit(screen(), screen(banner=124), screen(banner=124))
        self.read.side_effect = [decision("home"), decision("wait"), decision("special", (301, 931))]
        visit.login()
        visit.open_special()
        self.assertIs(self.read.call_args_list[1].args[0], visit.images[0])
        self.assertEqual(set(self.read.call_args.kwargs["options"]), {"special"})
        self.assertEqual(self.read.call_args.args[0][600, 0, 0], 124)
        self.assertEqual(visit.phone.actions, [(3, dict(op="tap", x=602, y=1862))])
        visit.memory.record.assert_not_called()
        with self.assertRaises(Unrecognized):
            visit.open_special()
        self.assertEqual(len(visit.phone.actions), 1)

    def test_expired_home_is_replaced_before_asking_about_special(self):
        visit = self.visit(screen(), screen(banner=108), screen(banner=108))
        self.read.side_effect = [decision("home"), decision("special", (247, 972))]
        visit.login()
        self.pause(MENU_MAX_AGE + 1)
        visit.open_special()
        self.assertEqual(self.read.call_args.args[0][600, 0, 0], 108)
        self.assertEqual(visit.phone.actions, [(3, dict(op="tap", x=494, y=1944))])

    def test_popup_over_special_after_jev_blocks_the_tap(self):
        popup = screen()
        popup[900:960, 235:315] = 0
        visit = self.visit(screen(), popup)
        self.read.side_effect = [decision("home"), decision("special", (270, 940))]
        visit.login()
        with self.assertRaises(NavigationIncomplete):
            visit.open_special()
        self.assertFalse(visit.phone.actions)

    def test_special_timeout_is_read_only(self):
        visit = self.visit(screen())
        self.read.return_value = decision("home")
        visit.login()
        visit.phone.frames = repeat(screen())
        self.read.return_value = decision("wait")
        start = self.now
        with (patch("drapo.vision_agent.recover", return_value=decision("wait")) as agent,
              self.assertRaisesRegex(NavigationIncomplete, "特別地下城按鈕仍未就緒，沒有點擊。")):
            visit.open_special()
        agent.assert_called()
        self.assertAlmostEqual(self.now - start, STEP_LIMIT)
        self.assertFalse(visit.phone.actions)
        visit.memory.record.assert_not_called()

    def test_role_change_while_waiting_never_reaches_jev(self):
        visit = self.visit(screen(), screen(role=2))
        self.read.side_effect = [decision("home"), decision("wait")]
        visit.login()
        with self.assertRaises(UnsafeMenu):
            visit.open_special()
        self.assertEqual(self.read.call_count, 2)
        self.assertFalse(visit.phone.actions)
        visit.memory.record.assert_not_called()

    def test_keyboard_and_input_fields_block_navigation(self):
        from .jev_menu import read_menu
        self.read.side_effect = read_menu
        for keyboard in (False, True):
            with self.subTest(keyboard=keyboard):
                image = screen()
                visit = self.visit(image)
                if keyboard:
                    visit.phone.cmd.return_value = b"mInputShown=true"
                else:
                    image[450:480, 100:430] = 255
                with self.assertRaises(UnsafeMenu):
                    visit.login()
                self.assertFalse(visit.phone.actions)
                visit.memory.record.assert_not_called()

    def test_stop_during_return_does_not_register_success(self):
        visit = self.visit(screen(), screen(), screen())
        self.read.side_effect = [decision("dungeon", (42, 1123)), decision("stop")]
        with (patch("drapo.vision_agent.recover", return_value=decision("stop")),
              self.assertRaises(NavigationIncomplete)):
            visit.login()
        self.assertEqual(len(visit.phone.actions), 1)
        visit.memory.record.assert_not_called()

    def test_other_role_after_acknowledged_home_button_is_not_a_success(self):
        visit = self.visit(screen(), screen(), screen(role=2))
        self.read.return_value = decision("cards", (51, 1122))
        with self.assertRaises(UnsafeMenu):
            visit.login()
        self.read.assert_called_once()
        self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=102, y=2244))])
        visit.memory.record.assert_not_called()

    def test_fresh_target_cannot_extend_the_step_in_the_input_queue(self):
        visit = self.visit(screen(), screen(), screen())
        self.read.side_effect = [decision("home"), decision("wait"), decision("special", (300, 988))]
        visit.login()
        visit.pause = lambda _: self.pause(STEP_LIMIT - 2)

        def queued(action, *, frame, before_input):
            self.pause(2)
            before_input()
            self.fail("expired step reached the phone")

        visit.phone.act = Mock(side_effect=queued)
        with self.assertRaises(NavigationIncomplete):
            visit.open_special()
        visit.phone.act.assert_called_once()
        self.assertFalse(visit.phone.actions)

    def test_queued_input_rechecks_sequence_and_age(self):
        for expired in (False, True):
            with self.subTest(expired=expired):
                visit = self.visit(screen(), screen())
                self.read.side_effect = [decision("home"), decision("special", (300, 988))]
                visit.login()

                def queued(action, *, frame, before_input):
                    if expired:
                        self.pause(MENU_MAX_AGE + 1)
                    else:
                        visit.sequence += 1
                    before_input()
                    self.fail("invalid tap reached the phone")

                visit.phone.act = Mock(side_effect=queued)
                with self.assertRaises(Unrecognized):
                    visit.open_special()
                visit.phone.act.assert_called_once()
                visit.memory.record.assert_not_called()
