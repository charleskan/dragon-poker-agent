"""Exercise the real VMOS pre-navigation path with synthetic frames and model decisions."""
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.device import Frame, PACKAGE
from drapo.jev import Box, Decision, JevError
from drapo.quests import CATALOGUE
from drapo.registration import Unrecognized
from drapo.vision_agent import RecoveryDecision, VisionError
from .cloud_vision import connect
from .jev_menu import read_menu
from .menus import UnsafeMenu
from .vmos_route import MENU_MAX_AGE, NavigationIncomplete, V08Route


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
        self.enterContext(patch("portal.menu_session.recognize", return_value=[]))
        self.recover = self.enterContext(patch("drapo.vision_agent.recover", return_value=WAIT))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))

    def screens(self, *pages):
        # None marks a fresh local verification frame, which must never call either provider.
        self.read.side_effect = [p for p in pages if p is not None]
        image = np.zeros((1600, 720, 3), np.uint8)
        image[::5] = 120  # Local target verification needs real contrast.
        frames = [Frame(image.copy(), PACKAGE, 1080, 2400, n+1) for n in range(len(pages))]
        source = iter(frames)

        def observe():
            frame = next(source)
            frame.seq += self.phone.act.call_count
            return frame

        self.phone.observe.side_effect = observe
        return frames

    def prepare(self):
        self.route.prepare(self.phone, Mock(), self.stop, deadline=getattr(self, "deadline", float("inf")))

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

    def test_one_decision_per_target_rechecks_fresh_pixels_and_only_observes_stage(self):
        frames = self.screens(HOME, None, STAGE)
        self.prepare()
        self.assertEqual(self.phone.observe.call_count, 3)
        self.assertEqual(self.read.call_count, 2)
        first, second = self.read.call_args_list
        self.assertEqual(first.args[0].shape, (1200, 540, 3))
        self.assertIs(first.kwargs["screen_log"], self.log)
        self.assertIsNone(first.kwargs["last_action"])
        self.assertEqual(second.kwargs["last_action"], "dungeon")
        self.assertIsNone(second.kwargs["options"]["stage"][1])
        self.assertNotIn("depart", second.kwargs["options"])
        self.phone.act.assert_called_once_with(dict(op="tap", x=216, y=1800), frame=frames[1], before_input=ANY)
        self.phone.check_game.assert_not_called()
        self.recover.assert_not_called()

    def test_first_unknown_reobserves_without_calling_gemini(self):
        self.screens(UNKNOWN, STAGE)[1].image[400:600] = 200
        self.prepare()
        self.assertEqual(self.phone.observe.call_count, 2)
        self.recover.assert_not_called()
        self.log.known.assert_called_once()
        self.stop.wait.assert_called_once_with(1)
        self.phone.act.assert_not_called()

    def test_single_bounded_wait_cannot_extend_on_a_persistent_unknown(self):
        self.deadline = self.clock + 60
        self.screens(UNKNOWN, None, None)
        self.stop.wait.side_effect = lambda delay: setattr(self, "clock", self.clock + (60 if self.recover.called else delay))
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.recover.assert_called_once()
        frames, = self.recover.call_args.args
        self.assertEqual([(f.seq, f.duplicates) for f in frames], [(2, 1)])
        self.assertEqual(self.stop.wait.call_args_list, [call(1), call(1)])
        self.log.known.assert_not_called()
        self.phone.act.assert_not_called()

    def test_ordinary_quest_hands_over_navigation_goal_and_masked_frames(self):
        self.deadline = 180
        self.recover.return_value = menu("finish")
        frames = self.screens(UNKNOWN, UNKNOWN, STAGE)
        for n, f in enumerate(frames[:2]):
            f.image[:100] = 170
            f.image[400:500] = 80 + 80*n
        with patch("portal.vmos_unknown.observe_menu") as observe:
            self.prepare()
        observe.assert_not_called()
        self.recover.assert_called_once()
        history, = self.recover.call_args.args
        self.assertIn("without selecting a stage", self.recover.call_args.kwargs["goal"])
        self.assertEqual([f.seq for f in history], [1, 2])
        self.assertEqual([f.image[310, 100, 0] for f in history], [80, 160])
        for f in history:
            self.assertFalse(f.image[:71, :137].any())
        self.assertEqual(self.recover.call_args.kwargs["phase"], "menu")
        self.assertGreater(self.recover.call_args.kwargs["timeout"], 150)
        self.log.unknown.assert_called_once()
        self.assertEqual(self.log.unknown.call_args.args, ("menu",))
        saved = self.log.unknown.call_args.kwargs["image"]
        self.assertTrue(saved[:71, :137].all())
        self.assertFalse(np.shares_memory(saved, history[-1].image))
        self.phone.act.assert_not_called()

    def notice(self):
        frames = self.screens(UNKNOWN, None, None, None, STAGE)
        for f in frames[:3]:
            f.image[960:1030:3, 270:445] = 180
        self.enterContext(patch("portal.menu_session.recognize", return_value=[
            dict(text="お知らせ", x=190, y=380, w=160, h=32, confidence=.98),
            dict(text="閉じる", x=216, y=720, w=108, h=48, confidence=.98)]))
        self.recover.return_value = RecoveryDecision("tap", None, None, None, points=(500, 620))
        self.recover.side_effect = [self.recover.return_value, menu("finish")]
        return frames

    def test_notice_recovery_uses_one_fresh_acknowledged_input_then_resumes_jev(self):
        frames = self.notice()
        self.prepare()
        self.assertEqual(self.recover.call_count, 2)
        self.assertEqual(self.recover.call_args.kwargs["last_action"], dict(op="tap", x=500, y=620))
        self.phone.act.assert_called_once_with(dict(op="tap", x=540, y=1488), frame=frames[2], before_input=ANY)
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(frames[4].seq, 6)
        self.route.memory.learn.assert_called_once()
        self.assertEqual(self.route.memory.learn.call_args.args[-2:], ("tap", "stage"))

    def test_repeated_verified_notice_needs_no_gemini_but_still_rechecks_the_close(self):
        frames = self.notice()
        self.route.memory.hint.return_value = "tap -> stage"
        self.route.memory.recommend.side_effect = lambda key, image, labels: (
            ("tap", "stage", list(labels)[-1], (), None) if self.phone.observe.call_count == 2 else None)
        self.prepare()
        self.recover.assert_not_called()
        self.phone.act.assert_called_once_with(dict(op="tap", x=540, y=1488), frame=frames[2], before_input=ANY)

    def test_notice_changed_during_recovery_cannot_enable_an_input_or_learning(self):
        frames = self.notice()
        frames[2].image.fill(0)
        self.prepare()
        self.assertEqual(self.recover.call_count, 2)
        self.phone.act.assert_not_called()
        self.route.memory.learn.assert_not_called()

    def test_slow_agent_can_act_after_comparing_a_fresh_frame(self):
        self.notice()
        self.deadline = self.clock + 250

        def late_reply(*args, **kwargs):
            if self.recover.call_count > 1:
                return menu("finish")
            self.clock += 125
            return self.recover.return_value

        self.recover.side_effect = late_reply
        self.prepare()
        self.phone.act.assert_called_once()
        self.route.memory.learn.assert_called_once()

    def test_jev_stop_on_shop_text_yields_to_gemini(self):
        self.screens(menu("stop"), STAGE)
        self.recover.return_value = menu("finish")
        with patch("portal.menu_session.recognize", return_value=[{"text": "竜石を購入"}]):
            self.prepare()
        self.recover.assert_called_once()
        self.phone.act.assert_not_called()

    def test_unoffered_departure_is_not_a_navigation_action(self):
        self.screens(menu("depart"))
        with self.assertRaises(UnsafeMenu):
            self.prepare()
        self.recover.assert_not_called()
        self.phone.act.assert_not_called()

    def test_same_screen_skips_repeat_jev_after_failure(self):
        self.screens(UNKNOWN, UNKNOWN)
        self.read.side_effect = read_menu
        self.recover.side_effect = VisionError("unavailable", called=True)
        with (patch.dict("os.environ", DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="offline"),
              patch("portal.jev_menu.JevClient.decide", side_effect=JevError()) as jev,
              self.assertRaises(NavigationIncomplete)):
            self.prepare()
        self.assertEqual(jev.call_count, 1)
        self.recover.assert_called_once()
        self.phone.act.assert_not_called()
        self.assertEqual(self.phone.observe.call_count, 2)

    def test_unusable_tap_requests_another_frame_then_honors_agent_stop(self):
        self.screens(UNKNOWN, UNKNOWN, None)
        self.recover.side_effect = [menu("tap"), menu("stop")]
        with self.assertRaises(NavigationIncomplete):
            self.prepare()
        self.assertEqual(self.recover.call_count, 2)
        self.assertIn("malformed", self.recover.call_args.kwargs["goal"])
        self.phone.act.assert_not_called()

    def test_no_model_without_current_identity(self):
        self.identity.owns.return_value = False
        self.screens(UNKNOWN)
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.read.assert_not_called()
        self.recover.assert_not_called()
        self.phone.act.assert_not_called()

    def test_transition_wait_and_outgoing_screen_never_replay_first_tap(self):
        frames = self.screens(HOME, None, WAIT, HOME, STAGE)
        self.prepare()
        self.recover.assert_not_called()
        self.phone.act.assert_called_once_with(dict(op="tap", x=216, y=1800), frame=frames[1], before_input=ANY)
        self.route.memory.record.assert_called_once_with("home", "dungeon", "stage")
        self.route.memory.miss.assert_not_called()

    def test_slow_menu_can_still_navigate_but_a_stale_model_answer_is_dropped(self):
        for delay in (12, MENU_MAX_AGE + 1):
            with self.subTest(delay=delay):
                self.phone.act.reset_mock()
                self.screens(HOME, None, STAGE)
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

    def test_same_step_respects_the_lease_deadline(self):
        self.deadline = self.clock + 70
        for i, frame in enumerate(self.screens(*([WAIT] * 4))):
            frame.image[500:900] = 50 * i  # Ongoing animation, no repeated static frame.

        def read(*args, **kwargs):
            self.clock += 18
            return WAIT

        self.read.side_effect = read
        with self.assertRaises(NavigationIncomplete):
            self.prepare()
        self.assertEqual(self.log.decision.call_args.kwargs["reason"], "no_progress")
        self.phone.act.assert_not_called()

    def test_total_navigation_deadline_still_applies_to_a_fresh_frame(self):
        self.deadline = self.clock + 100
        pages = (WAIT, WAIT, HOME, None, WAIT, WAIT, WAIT, EVERYONE, None)
        for i, (page, frame) in enumerate(zip(pages, self.screens(*pages))):
            if page == WAIT:
                frame.image[500:900] = 30 * i
        replies = iter(p for p in pages if p is not None)

        def read(*args, **kwargs):
            reply = next(replies)
            if reply == WAIT:
                self.clock += 18
            return reply

        def queued(action, *, frame, before_input):
            if action["x"] == 216:
                return self.acknowledge(action, frame=frame, before_input=before_input)
            self.clock += 5
            before_input()
            self.fail("gesture after the navigation deadline")

        self.read.side_effect = read
        self.phone.act.side_effect = queued
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.assertEqual(self.phone.act.call_count, 2)

    def test_expiry_or_stop_inside_input_lock_prevents_gesture(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                self.screens(HOME, None)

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
                self.route.memory.record.assert_not_called()

    def test_verified_transitions_use_viewport_for_scroll_and_record_only_gesture_names(self):
        frames = self.screens(HOME, None, EVERYONE, None, SCROLL, None, AREA, None, STAGE)
        # A change in the left half of the reported viewport confirms movement.
        for frame in frames[6:8]:
            frame.image[500:1000, 100:300] = 85
        self.prepare()
        self.assertEqual(self.route.memory.record.call_args_list, [
            call("home", "dungeon", "everyone"), call("everyone", "everyone", "areas"),
            call("areas", "scroll", "areas"), call("areas", "area", "stage"),
        ])
        self.route.memory.miss.assert_not_called()
        self.assertEqual([c.args[0] for c in self.phone.act.call_args_list], [
            dict(op="tap", x=216, y=1800), dict(op="tap", x=540, y=600),
            dict(op="swipe", x=540, y=1704, x2=540, y2=696, ms=375), dict(op="tap", x=540, y=1200),
        ])

    def test_unexpected_return_to_home_counts_one_miss(self):
        self.screens(EVERYONE, None, HOME, None, STAGE)
        self.prepare()
        self.route.memory.miss.assert_called_once_with("everyone", "everyone")
        self.route.memory.record.assert_called_once_with("home", "dungeon", "stage")

    def test_a_stuck_list_cannot_repeat_the_scroll(self):
        self.screens(SCROLL, None, *([SCROLL] * 22))
        with self.assertRaises(NavigationIncomplete):
            self.prepare()
        self.phone.act.assert_called_once()
        self.route.memory.record.assert_not_called()

    def test_cancellation_during_recovery_prevents_further_wait_or_input(self):
        def cancel(*args, **kwargs):
            self.stop.is_set.return_value = True
            return WAIT

        self.recover.side_effect = cancel
        self.screens(UNKNOWN, UNKNOWN)
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.stop.wait.assert_called_once_with(1)
        self.phone.act.assert_not_called()

    def test_event_menu_returns_once_to_reported_home_button_and_rechecks_role(self):
        frames = self.screens(menu("collab", .08, .93, .16, .97), None, HOME, None, STAGE)
        self.prepare()
        self.assertIs(self.phone.act.call_args_list[0].kwargs["frame"], frames[1])
        self.assertEqual([c.args[0] for c in self.phone.act.call_args_list],
                         [dict(op="tap", x=130, y=2280), dict(op="tap", x=216, y=1800)])
        self.assertEqual(self.route.memory.record.call_args_list, [
            call("collab", "home", "home"), call("home", "dungeon", "stage")])
        self.recover.assert_not_called()

    def test_event_return_cannot_skip_the_lobby(self):
        self.screens(menu("event_list", .08, .93, .16, .97), None, STAGE)
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.phone.act.assert_called_once()
        self.route.memory.record.assert_not_called()

    def test_agent_stop_and_unconfirmed_input_do_not_share_an_outcome(self):
        self.screens(UNKNOWN, UNKNOWN)
        self.recover.return_value = menu("stop")
        with self.assertRaises(NavigationIncomplete):
            self.prepare()
        self.screens(HOME, None)
        self.phone.act.side_effect = None
        self.phone.act.return_value = {}
        with self.assertRaises(Unrecognized) as caught:
            self.prepare()
        self.assertNotIsInstance(caught.exception, NavigationIncomplete)
        self.phone.act.assert_called_once()
        self.route.memory.record.assert_not_called()
        self.route.memory.miss.assert_not_called()

    def test_duplicate_or_skipped_sequence_cannot_authorize_a_tap(self):
        for seq in (1, 9):
            with self.subTest(seq=seq), self.assertRaises(Unrecognized):
                frames = self.screens(WAIT, HOME)
                frames[1].seq = seq
                self.prepare()
        self.assertEqual(self.read.call_count, 2)
        self.phone.act.assert_not_called()

    def test_fresh_target_must_match_the_jev_proposal(self):
        frames = self.screens(HOME, None)
        # Only change the proposed button. A full-frame mean difference is too small to notice.
        frames[1].image[1152:1248, 87:201] = 200
        with self.assertRaises(NavigationIncomplete):
            self.prepare()
        self.read.assert_called_once()
        self.phone.act.assert_not_called()

    def test_role_change_after_proposal_vetoes_the_same_pixels(self):
        self.screens(HOME, None)
        self.identity.owns.side_effect = [True, False]
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.read.assert_called_once()
        self.phone.act.assert_not_called()

    def test_fresh_check_cannot_reuse_the_original_sequence(self):
        frames = self.screens(HOME, None)
        frames[1].seq = frames[0].seq
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.read.assert_called_once()
        self.phone.act.assert_not_called()

    def test_sequence_must_advance_from_the_acknowledgement(self):
        frames = self.screens(HOME, None, EVERYONE)
        frames[2].seq = 2
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.phone.act.assert_called_once()
        self.read.assert_called_once()
