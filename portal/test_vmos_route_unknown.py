"""Pre-navigation only. Synthetic frames and a mocked read-only advisor."""
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.device import Frame, PACKAGE
from drapo.jev import Decision
from drapo.quests import CATALOGUE
from drapo.registration import Unrecognized
from .cloud_vision import connect
from .vmos_route import MENU_MAX_AGE, NavigationIncomplete, V08Route
from .vmos_unknown import consult


STAGE = ("stage", dict(op="tap", x=700, y=569))
HOME = ("dungeon", dict(op="tap", x=177, y=1932))
EVERYONE = ("everyone", dict(op="tap", x=530, y=614))


class V08PreNavigationTests(SimpleTestCase):
    def setUp(self):
        self.stop, self.phone, self.log = Mock(), Mock(), Mock()
        self.stop.is_set.return_value = False
        self.clock = 1.
        self.enterContext(patch("portal.vmos_route.time", monotonic=lambda: self.clock))
        self.stop.wait.side_effect = lambda delay: setattr(self, "clock", self.clock + delay)
        self.identity = Mock()
        self.identity.owns.return_value = True
        self.route = V08Route(Mock(), self.identity, CATALOGUE["grass"])
        self.route.screen_log = self.log
        self.identify = self.enterContext(patch("portal.vmos_route.identify"))
        self.consult = self.enterContext(patch("portal.vmos_unknown.consult", return_value="wait"))

    def screens(self, *pages):
        self.identify.side_effect = pages
        frames = [Frame(np.zeros((1600, 720, 3), np.uint8), PACKAGE, 1080, 2400, n+1)
                  for n in range(len(pages))]
        self.phone.observe.side_effect = frames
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

    def test_changing_unknown_context_then_require_two_new_stage_frames(self):
        frames = self.screens(STAGE, None, None, STAGE, STAGE)
        frames[1].image.fill(155)
        self.prepare()
        self.assertEqual(self.phone.observe.call_count, 5)
        self.consult.assert_called_once()
        phone, frame, identity, log = self.consult.call_args.args
        self.assertIs(phone, self.phone)
        self.assertIs(identity, self.identity)
        self.assertIs(log, self.log)
        kw = dict(self.consult.call_args.kwargs)
        self.assertTrue((kw.pop("previous") == 155).all())
        self.assertEqual(kw, {"phase": "menu", "last_action": None, "elapsed_ms": 600})
        self.assertEqual((frame.seq, frame.image.shape), (3, (1200, 540, 3)))
        self.assertLessEqual(frame.captured, frame.received)
        self.log.known.assert_called()
        self.log.unknown.assert_not_called()
        self.stop.wait.assert_called_with(.5)
        self.phone.act.assert_not_called()

    def test_single_bounded_wait_cannot_extend_on_a_persistent_unknown(self):
        self.screens(None, None, None)
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.consult.assert_called_once()
        self.stop.wait.assert_called_with(3)
        self.log.known.assert_not_called()
        self.phone.act.assert_not_called()

    def test_passive_consult_masks_identity_and_exposes_no_gestures_to_model(self):
        frames = self.screens(None, None, STAGE, STAGE)
        for frame in frames[:2]:
            frame.image[:100] = 170
            frame.image[400:500] = 80
        self.phone.cmd.return_value = b"mInputShown=false"
        self.consult.side_effect = consult
        with (patch("portal.vmos_unknown.recognize", return_value=[{"text": "ダンジョン"}]),
              patch("drapo.vision_agent.decide", return_value=Decision("wait", .97, 0., None)) as model):
            self.prepare()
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

    def test_stop_or_unexpected_advice_cannot_authorize_input(self):
        for advice in ("stop", "tap"):
            with self.subTest(advice=advice), self.assertRaises(Unrecognized):
                self.consult.return_value = advice
                self.screens(None, None)
                self.prepare()
        self.assertEqual(self.consult.call_count, 2)
        self.phone.act.assert_not_called()

    def test_no_advice_without_current_identity_and_sequence(self):
        self.screens(None, None)
        self.identity.owns.side_effect = [True, False]
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.identity.owns.side_effect = None
        frames = self.screens(None, None)
        frames[1].seq = 9
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.consult.assert_not_called()
        self.phone.act.assert_not_called()

    def test_transition_uses_only_local_checks_and_never_replays_first_tap(self):
        frames = self.screens(HOME, HOME, None, None, STAGE, STAGE)
        self.phone.act.return_value = {"seq": 3}
        self.prepare()
        self.consult.assert_not_called()
        self.phone.act.assert_called_once_with(HOME[1], frame=frames[1], before_input=ANY)
        self.log.game.record.assert_not_called()
        self.log.game.miss.assert_not_called()

    def slow_observations(self, frames):
        source = iter(frames)

        def observe():
            self.clock += 12
            return next(source)

        self.phone.observe.side_effect = observe

    def test_slow_matching_menu_frames_can_still_navigate(self):
        frames = self.screens(HOME, HOME, STAGE, STAGE)
        for frame, seq in zip(frames, (1, 2, 4, 5)):
            frame.seq = seq
        self.slow_observations(frames)
        self.phone.act.side_effect = self.acknowledge
        self.prepare()
        self.phone.act.assert_called_once_with(HOME[1], frame=frames[1], before_input=ANY)
        self.phone.check_game.assert_not_called()

    def test_total_navigation_deadline_still_applies_to_a_fresh_frame(self):
        frames = self.screens(HOME, EVERYONE, HOME, EVERYONE, HOME, EVERYONE, HOME, HOME)
        self.slow_observations(frames)

        def queued(action, *, frame, before_input):
            # Eight captures and seven waits took 99.5s. Only the last frame is fresh.
            self.clock += 1
            before_input()
            self.fail("gesture after the navigation deadline")

        self.phone.act.side_effect = queued
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.phone.act.assert_called_once_with(HOME[1], frame=frames[-1], before_input=ANY)

    def test_expiry_or_stop_inside_input_lock_prevents_gesture(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                self.screens(HOME, HOME)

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

    def test_verified_transitions_share_only_menu_and_gesture_names(self):
        scroll = ("scroll", dict(op="swipe", x=862, y=1890, x2=862, y2=638, ms=375))
        area = ("area", dict(op="tap", x=644, y=2090))
        frames = self.screens(HOME, HOME, EVERYONE, EVERYONE, scroll, scroll, area, area, STAGE, STAGE)
        for index, frame in enumerate(frames):
            frame.seq = index + 1 + index // 2
        for frame in frames[6:8]:
            frame.image.fill(85)
        self.phone.act.side_effect = self.acknowledge
        self.prepare()
        self.assertEqual(self.log.game.record.call_args_list, [
            call("home", "dungeon", "everyone"), call("everyone", "everyone", "areas"),
            call("areas", "scroll", "areas"), call("areas", "area", "stage"),
        ])
        self.log.game.miss.assert_not_called()
        self.assertEqual(self.phone.act.call_count, 4)

    def test_unexpected_stable_return_to_home_counts_one_miss(self):
        self.screens(EVERYONE, EVERYONE, HOME, HOME, STAGE, STAGE)
        self.phone.act.side_effect = self.acknowledge
        self.prepare()
        self.log.game.miss.assert_called_once_with("everyone", "everyone")
        self.log.game.record.assert_not_called()

    def test_cancellation_during_consult_prevents_wait_or_input(self):
        def cancel(*args, **kwargs):
            self.stop.is_set.return_value = True
            return "wait"

        self.consult.side_effect = cancel
        self.screens(None, None)
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.stop.wait.assert_called_once_with(.6)
        self.phone.act.assert_not_called()

    def test_stable_event_menu_returns_once_and_rechecks_home_before_dungeon(self):
        frames = self.screens(None, None, None, HOME, HOME, STAGE, STAGE)
        for frame, seq in zip(frames, (1, 2, 3, 5, 6, 8, 9)):
            frame.seq = seq
        self.phone.act.side_effect = self.acknowledge
        with patch("portal.vmos_visit.event_menu", side_effect=["event_list", "collab", "collab"]):
            self.prepare()
        self.assertIs(self.phone.act.call_args_list[0].kwargs["frame"], frames[2])
        self.assertEqual([c.args[0] for c in self.phone.act.call_args_list],
                         [dict(op="tap", x=88, y=2290), HOME[1]])
        self.log.game.record.assert_called_once_with("collab", "home", "home")
        self.consult.assert_not_called()

    def test_safe_unknown_and_unconfirmed_input_do_not_share_an_outcome(self):
        self.screens(None, None)
        self.consult.return_value = "unknown"
        with self.assertRaises(NavigationIncomplete):
            self.prepare()
        self.screens(HOME, HOME)
        self.phone.act.return_value = {}
        with self.assertRaises(Unrecognized) as caught:
            self.prepare()
        self.assertNotIsInstance(caught.exception, NavigationIncomplete)
        self.phone.act.assert_called_once()
        self.log.game.record.assert_not_called()
        self.log.game.miss.assert_not_called()

    def test_duplicate_sequence_cannot_authorize_a_tap(self):
        frames = self.screens(HOME, HOME)
        frames[1].seq = frames[0].seq
        with self.assertRaises(Unrecognized):
            self.prepare()
        self.phone.act.assert_not_called()
