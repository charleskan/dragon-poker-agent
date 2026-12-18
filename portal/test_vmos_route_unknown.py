"""Exercise the real VMOS pre-navigation path with synthetic frames and model decisions."""
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.device import Frame, PACKAGE
from drapo.jev import Box, Decision, JevError
from drapo.quests import CATALOGUE
from drapo.registration import Unrecognized
from .cloud_vision import connect
from .jev_menu import read_menu
from .menus import UnsafeMenu
from .vmos_route import MENU_MAX_AGE, NavigationIncomplete, V08Route
from .vmos_unknown import consult


def menu(choice, *edges):
    return Decision(choice, .99, .99, Box(*edges, .99) if edges else None)


STAGE = menu("stage")
HOME = menu("dungeon", .12, .72, .28, .78)
EVERYONE = menu("everyone", .37, .22, .63, .28)
SCROLL = menu("scroll", .1, .2, .9, .8)
AREA = menu("area", .1, .46, .9, .54)
UNKNOWN = menu("unknown")
WAIT = menu("wait")


class V08PreNavigationTests(SimpleTestCase):
    def setUp(self):
        self.stop, self.phone, self.log = Mock(), Mock(), Mock()
        self.stop.is_set.return_value = False
        self.clock = 1.
        self.enterContext(patch("portal.vmos_route.time", monotonic=lambda: self.clock))
        self.stop.wait.side_effect = lambda delay: setattr(self, "clock", self.clock + delay)
        self.phone.cmd.return_value = b"mInputShown=false"
        self.phone.act.side_effect = self.acknowledge
        self.identity = Mock()
        self.identity.owns.return_value = True
        self.route = V08Route(Mock(), self.identity, CATALOGUE["grass"])
        self.route.screen_log = self.log
        self.read = self.enterContext(patch("portal.jev_menu.read_menu"))
        self.consult = self.enterContext(patch("portal.vmos_unknown.consult", return_value="wait"))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))

    def screens(self, *pages):
        self.read.side_effect = pages
        frames = [Frame(np.zeros((1600, 720, 3), np.uint8), PACKAGE, 1080, 2400, n+1)
                  for n in range(len(pages))]
        source = iter(frames)

        def observe():
            frame = next(source)
            frame.seq += self.phone.act.call_count
            return frame

        self.phone.observe.side_effect = observe
        return frames

    def prepare(self):
        self.route.prepare(self.phone, Mock(), self.stop)

    @staticmethod
    def acknowledge(action, *, frame, before_input):
        before_input()
        return {"seq": frame.seq + 1}

    def test_connect_attaches_the_job_screen_log(self):
        args = SimpleNamespace(identity=self.identity, screen_log=self.log, quest_entry=CATALOGUE["grass"])
        runner = Mock()
        runner.tenant.provider = "vmos"
        with patch("portal.cloud_vision.Memory"):
            connect(runner, args, None)
        self.assertIsInstance(args.calibrated, V08Route)
        self.assertIs(args.visual_route.screen_log, self.log)

    def test_one_decision_per_frame_uses_the_reported_target_and_only_observes_stage(self):
        frames = self.screens(HOME, STAGE)
        self.prepare()
        self.assertEqual(self.phone.observe.call_count, 2)
        self.assertEqual(self.read.call_count, 2)
        first, second = self.read.call_args_list
        self.assertEqual(first.args[0].shape, (1200, 540, 3))
        self.assertIs(first.kwargs["screen_log"], self.log)
        self.assertIsNone(first.kwargs["last_action"])
        self.assertEqual(second.kwargs["last_action"], "dungeon")
        self.assertIsNone(second.kwargs["options"]["stage"][1])
        self.assertNotIn("depart", second.kwargs["options"])
        self.phone.act.assert_called_once_with(dict(op="tap", x=216, y=1800), frame=frames[0], before_input=ANY)
        self.phone.check_game.assert_not_called()
        self.consult.assert_not_called()

    def test_unknown_consults_only_gemini_on_the_same_frame_then_reads_a_new_stage(self):
        frames = self.screens(UNKNOWN, STAGE)
        frames[0].image.fill(155)
        self.prepare()
        self.assertEqual(self.phone.observe.call_count, 2)
        self.consult.assert_called_once()
        phone, frame, identity, log = self.consult.call_args.args
        self.assertIs(phone, self.phone)
        self.assertIs(identity, self.identity)
        self.assertIs(log, self.log)
        self.assertEqual(self.consult.call_args.kwargs, {"phase": "menu", "after_jev": True})
        self.assertIs(frame.image, self.read.call_args_list[0].args[0])
        self.assertEqual((frame.seq, frame.image.shape), (1, (1200, 540, 3)))
        self.assertLessEqual(frame.captured, frame.received)
        self.log.known.assert_called_once()
        self.stop.wait.assert_called_once_with(3)
        self.phone.act.assert_not_called()

    def test_single_bounded_wait_cannot_extend_on_a_persistent_unknown(self):
        self.screens(UNKNOWN, UNKNOWN)
        with self.assertRaises(NavigationIncomplete):
            self.prepare()
        self.consult.assert_called_once()
        self.stop.wait.assert_called_once_with(3)
        self.log.known.assert_not_called()
        self.phone.act.assert_not_called()

    def test_passive_consult_masks_identity_and_exposes_no_gestures_to_model(self):
        frames = self.screens(UNKNOWN, STAGE)
        frames[0].image[:100] = 170
        frames[0].image[400:500] = 80
        self.consult.side_effect = consult
        with (patch("portal.vmos_unknown.recognize", return_value=[{"text": "ダンジョン"}]),
              patch("portal.vmos_unknown.observe_menu") as observe,
              patch("drapo.vision_agent.decide", return_value=Decision("wait", .97, 0., None)) as model):
            self.prepare()
        observe.assert_not_called()
        model.assert_called_once()
        image, actions = model.call_args.args
        self.assertFalse(actions)
        self.assertFalse(image[:71, :137].any())
        self.assertTrue(image[310:350].any())
        self.log.unknown.assert_called_once()
        self.assertEqual(self.log.unknown.call_args.args, ("menu",))
        saved = self.log.unknown.call_args.kwargs["image"]
        self.assertTrue(saved[:71, :137].all())
        self.assertFalse(np.shares_memory(saved, image))
        self.phone.act.assert_not_called()

    def test_stop_and_unoffered_actions_never_get_a_second_opinion(self):
        for choice in ("stop", "depart"):
            with self.subTest(choice=choice), self.assertRaises(UnsafeMenu):
                self.screens(menu(choice))
                self.prepare()
        self.consult.assert_not_called()
        self.phone.act.assert_not_called()

    def test_unavailable_models_end_only_the_owned_task_without_repeating_jev(self):
        frame, = self.screens(UNKNOWN)
        frame.image[400:500] = 80
        self.read.side_effect = read_menu
        self.consult.side_effect = consult
        with (patch.dict("os.environ", DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="offline"),
              patch("portal.jev_menu.JevClient.decide", side_effect=JevError()) as jev,
              patch("portal.vmos_unknown.recognize", return_value=[{"text": "ダンジョン"}]),
              patch("drapo.vision_agent.decide", side_effect=JevError()) as gemini,
              self.assertRaises(NavigationIncomplete)):
            self.prepare()
        jev.assert_called_once()
        gemini.assert_called_once()
        self.phone.act.assert_not_called()
        self.phone.observe.assert_called_once()

    def test_stop_or_unexpected_advice_cannot_authorize_input(self):
        for advice in ("stop", "tap"):
            with self.subTest(advice=advice), self.assertRaises(Unrecognized):
                self.consult.return_value = advice
                self.screens(UNKNOWN)
                self.prepare()
        self.assertEqual(self.consult.call_count, 2)
        self.phone.act.assert_not_called()

    def test_no_model_without_current_identity_and_hidden_keyboard(self):
        self.identity.owns.return_value = False
        self.screens(UNKNOWN)
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.identity.owns.return_value = True
        for ime in (b"mInputShown=true", b""):
            with self.subTest(ime=ime), self.assertRaises(UnsafeMenu):
                self.phone.cmd.return_value = ime
                self.screens(HOME)
                self.prepare()
        self.read.assert_not_called()
        self.consult.assert_not_called()
        self.phone.act.assert_not_called()

    def test_transition_wait_and_outgoing_screen_never_replay_first_tap(self):
        frames = self.screens(HOME, WAIT, HOME, STAGE)
        self.prepare()
        self.consult.assert_not_called()
        self.phone.act.assert_called_once_with(dict(op="tap", x=216, y=1800), frame=frames[0], before_input=ANY)
        self.log.game.record.assert_not_called()
        self.log.game.miss.assert_not_called()

    def test_slow_menu_can_still_navigate_but_a_stale_model_answer_is_dropped(self):
        for delay in (12, MENU_MAX_AGE + 1):
            with self.subTest(delay=delay):
                self.phone.act.reset_mock()
                self.screens(HOME, STAGE)
                replies = iter((HOME, STAGE))

                def read(*args, **kwargs):
                    self.clock += delay
                    return next(replies)

                self.read.side_effect = read
                if delay <= MENU_MAX_AGE:
                    self.prepare()
                    self.phone.act.assert_called_once()
                else:
                    with self.assertRaises(Unrecognized):
                        self.prepare()
                    self.phone.act.assert_not_called()

    def test_total_navigation_deadline_still_applies_to_a_fresh_frame(self):
        self.screens(*([WAIT] * 5), HOME)
        replies = iter([WAIT] * 5 + [HOME])

        def read(*args, **kwargs):
            reply = next(replies)
            if reply == WAIT:
                self.clock += 18
            return reply

        def queued(action, *, frame, before_input):
            self.clock += 5
            before_input()
            self.fail("gesture after the navigation deadline")

        self.read.side_effect = read
        self.phone.act.side_effect = queued
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.phone.act.assert_called_once()

    def test_expiry_or_stop_inside_input_lock_prevents_gesture(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                self.screens(HOME)

                def queued(action, *, frame, before_input):
                    if cancel:
                        self.stop.is_set.return_value = True
                    else:
                        self.clock += MENU_MAX_AGE + 1
                    before_input()
                    self.fail("outdated gesture reached the handset")

                self.phone.act.side_effect = queued
                with self.assertRaises(Unrecognized):
                    self.prepare()
                self.phone.act.assert_called_once()
                self.phone.act.reset_mock()
                self.log.game.record.assert_not_called()

    def test_verified_transitions_use_viewport_for_scroll_and_record_only_gesture_names(self):
        frames = self.screens(HOME, EVERYONE, SCROLL, AREA, STAGE)
        # A change in the left half of the reported viewport confirms movement.
        frames[3].image[500:1000, 100:300] = 85
        self.prepare()
        self.assertEqual(self.log.game.record.call_args_list, [
            call("home", "dungeon", "everyone"), call("everyone", "everyone", "areas"),
            call("areas", "scroll", "areas"), call("areas", "area", "stage"),
        ])
        self.log.game.miss.assert_not_called()
        self.assertEqual([c.args[0] for c in self.phone.act.call_args_list], [
            dict(op="tap", x=216, y=1800), dict(op="tap", x=540, y=600),
            dict(op="swipe", x=540, y=1704, x2=540, y2=696, ms=375), dict(op="tap", x=540, y=1200),
        ])

    def test_unexpected_return_to_home_counts_one_miss(self):
        self.screens(EVERYONE, HOME, STAGE)
        self.prepare()
        self.log.game.miss.assert_called_once_with("everyone", "everyone")
        self.log.game.record.assert_not_called()

    def test_a_stuck_list_cannot_repeat_the_scroll(self):
        self.screens(*([SCROLL] * 22))
        with self.assertRaises(NavigationIncomplete):
            self.prepare()
        self.phone.act.assert_called_once()
        self.log.game.record.assert_not_called()

    def test_cancellation_during_consult_prevents_wait_or_input(self):
        def cancel(*args, **kwargs):
            self.stop.is_set.return_value = True
            return "wait"

        self.consult.side_effect = cancel
        self.screens(UNKNOWN)
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.stop.wait.assert_not_called()
        self.phone.act.assert_not_called()

    def test_event_menu_returns_once_to_reported_home_button_and_rechecks_role(self):
        frames = self.screens(menu("collab", .08, .93, .16, .97), HOME, STAGE)
        self.prepare()
        self.assertIs(self.phone.act.call_args_list[0].kwargs["frame"], frames[0])
        self.assertEqual([c.args[0] for c in self.phone.act.call_args_list],
                         [dict(op="tap", x=130, y=2280), dict(op="tap", x=216, y=1800)])
        self.log.game.record.assert_called_once_with("collab", "home", "home")
        self.consult.assert_not_called()

    def test_event_return_cannot_skip_the_lobby(self):
        self.screens(menu("event_list", .08, .93, .16, .97), STAGE)
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.phone.act.assert_called_once()
        self.log.game.record.assert_not_called()

    def test_safe_unknown_and_unconfirmed_input_do_not_share_an_outcome(self):
        self.screens(UNKNOWN)
        self.consult.return_value = "unknown"
        with self.assertRaises(NavigationIncomplete):
            self.prepare()
        self.screens(HOME)
        self.phone.act.side_effect = None
        self.phone.act.return_value = {}
        with self.assertRaises(Unrecognized) as caught:
            self.prepare()
        self.assertNotIsInstance(caught.exception, NavigationIncomplete)
        self.phone.act.assert_called_once()
        self.log.game.record.assert_not_called()
        self.log.game.miss.assert_not_called()

    def test_duplicate_or_skipped_sequence_cannot_authorize_a_tap(self):
        for seq in (1, 9):
            with self.subTest(seq=seq), self.assertRaises(Unrecognized):
                frames = self.screens(WAIT, HOME)
                frames[1].seq = seq
                self.prepare()
        self.assertEqual(self.read.call_count, 2)
        self.phone.act.assert_not_called()

    def test_sequence_must_advance_from_the_acknowledgement(self):
        frames = self.screens(HOME, EVERYONE)
        frames[1].seq = 1
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.phone.act.assert_called_once()
        self.read.assert_called_once()
