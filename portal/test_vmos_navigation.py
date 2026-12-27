from threading import Event
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.jev import Box, Decision
from drapo.vision_agent import RecoveryDecision
from drapo.registration import Unrecognized
from types import SimpleNamespace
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

    def visit(self, *frames):
        visit = VmosVisit(Mock(), Mock(), events_only=True)
        visit.phone, visit.sequence, visit.guard = Phone(*frames), None, Event()
        visit.identity.owns.side_effect = lambda im: im[43, 18, 0] == 1
        visit.memory, visit.rental, visit.runner = Mock(), Mock(), Mock()
        visit.pause = self.pause
        return visit

    def test_home_mismatch_requires_two_new_matching_frames_without_tapping(self):
        with patch("portal.vmos_visit.seen", side_effect=lambda image, cue: cue == "home"):
            visit = self.visit(screen(), screen(role=2), screen(), screen())
            visit.home_pair()
            self.assertEqual(visit.phone.seq, 4)
            self.assertFalse(visit.phone.actions)
            visit = self.visit(screen(role=2), screen(), screen(), screen(role=2))
            with self.assertRaises(UnsafeMenu):
                visit.home_pair()
            self.assertFalse(visit.phone.actions)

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

    def test_agent_observes_dim_transition_and_uses_a_fresh_position(self):
        visit = self.visit(screen(), screen() // 5, screen(banner=90), screen(banner=90), screen())
        self.read.return_value = decision("home")
        visit.login()
        tap = RecoveryDecision("tap", None, None, None, points=(500, 480))
        with patch("drapo.vision_agent.recover", side_effect=[decision("wait"), tap, decision("finish")]) as agent:
            visit.scan()
        self.assertEqual(agent.call_count, 3)
        visit.identity.owns.assert_not_called()
        self.assertEqual(visit.phone.actions, [(4, dict(op="tap", x=540, y=1152))])

    def test_animation_does_not_override_the_agent_gesture(self):
        visit = self.visit(screen(banner=20), screen(banner=180), screen())
        tap = RecoveryDecision("tap", None, None, None, points=(500, 500))
        with patch("drapo.vision_agent.recover", side_effect=[tap, decision("finish")]) as model:
            visit.scan()
        self.assertEqual(model.call_count, 2)
        self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=540, y=1200))])

    def test_keyboard_and_rectangular_controls_do_not_veto_a_menu_read(self):
        image = screen()
        image[450:480, 100:430] = 255
        visit = self.visit(image)
        visit.phone.cmd.return_value = b"mInputShown=true"
        self.read.return_value = decision("home")
        visit.login()
        self.read.assert_called_once()
        visit.phone.cmd.assert_not_called()
        self.assertFalse(visit.phone.actions)

    def test_stop_during_return_does_not_register_success(self):
        visit = self.visit(screen(), screen(), screen())
        self.read.side_effect = [decision("dungeon", (42, 1123)), decision("stop")]
        with (patch("drapo.vision_agent.recover", return_value=decision("stop")),
              self.assertRaises(NavigationIncomplete)):
            visit.login()
        self.assertEqual(len(visit.phone.actions), 1)
        visit.memory.record.assert_not_called()

    def test_return_transition_does_not_require_a_visible_name(self):
        visit = self.visit(screen(), screen(), screen() // 5, screen())
        self.read.side_effect = [decision("cards", (51, 1122)), decision("wait"), decision("home")]
        visit.login()
        visit.identity.owns.assert_not_called()
        self.assertEqual(visit.phone.actions, [(2, dict(op="tap", x=102, y=2244))])
        visit.memory.record.assert_called_once_with("cards", "home", "home")

    def test_fresh_target_cannot_extend_the_step_in_the_input_queue(self):
        visit = self.visit(screen(), screen(), screen())
        tap = RecoveryDecision("tap", None, None, None, points=(500, 600))
        self.enterContext(patch("drapo.vision_agent.recover", side_effect=[decision("wait"), tap]))
        self.enterContext(patch("portal.vmos_scan.monotonic", side_effect=lambda: self.now))
        visit.args = SimpleNamespace(vmos_until=self.now + 105)
        visit.pause = lambda _: self.pause(103)

        def queued(action, *, frame, before_input):
            self.pause(2)
            before_input()
            self.fail("expired step reached the phone")

        visit.phone.act = Mock(side_effect=queued)
        with self.assertRaises(NavigationIncomplete):
            visit.scan()
        visit.phone.act.assert_called_once()
        self.assertFalse(visit.phone.actions)

    def test_queued_input_rechecks_sequence_and_age(self):
        for expired in (False, True):
            with self.subTest(expired=expired):
                visit = self.visit(screen(), screen())
                tap = RecoveryDecision("tap", None, None, None, points=(500, 600))
                self.enterContext(patch("drapo.vision_agent.recover", return_value=tap))

                def queued(action, *, frame, before_input):
                    if expired:
                        self.pause(MENU_MAX_AGE + 1)
                    else:
                        visit.sequence += 1
                    before_input()
                    self.fail("invalid tap reached the phone")

                visit.phone.act = Mock(side_effect=queued)
                with self.assertRaises(Unrecognized):
                    visit.scan()
                visit.phone.act.assert_called_once()
                visit.memory.record.assert_not_called()
