"""Exercise the real Android sequence and coordinate scaling with in-memory screens."""

from collections import namedtuple
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np

from drapo.adb_runtime import Android, SUPPORTED_SIZES
from drapo.jev_screen import Screen
from drapo.registration import Unrecognized


Box = namedtuple("Box", "left top right bottom")
BUTTON = Box(.25, .4, .75, .5)
CARD = Box(.50, .70, .70, .86)


class Phone(Android):
    def __init__(self, size=(720, 1600)):
        super().__init__("simulation", "test")
        self.size = size
        self.pixels = np.full((*size[::-1], 3), 35, np.uint8)
        self.pixels[::4] = 100
        self.pin = Mock()
        self.foreground = Mock(return_value="jp.co.asobism.drapoker")
        self.image = Mock(side_effect=lambda: self.pixels.copy())
        self.cmd = Mock(return_value=b"mInputShown=false")
        self.act = Mock(wraps=self.act)


class ScreenTests(TestCase):
    def setUp(self):
        self.time = 100
        timer = patch("drapo.jev_screen.monotonic", side_effect=lambda: self.time)
        timer.start()
        self.addCleanup(timer.stop)
        self.phone = Phone()
        self.stop = Event()
        self.screen = Screen(self.phone, self.stop, 150)

    def test_shifted_box_uses_new_location_and_scales_once(self):
        for size in SUPPORTED_SIZES:
            phone = Phone(size)
            screen = Screen(phone, self.stop, 150)
            for i, left in enumerate((.1, .6)):
                frame = screen.capture()
                self.assertEqual(frame.image.shape, (*size[::-1], 3))
                self.assertEqual(frame.seq, i * 3 + 1)
                box = Box(left, .25, left + .2, .35)
                self.assertTrue(screen.execute(frame, box, "tap"))
                self.assertEqual(phone.act.call_args.kwargs["frame"].seq, frame.seq + 1)
                phone.cmd.assert_called_with("shell", "input", "tap",
                                             round((left + .1) * size[0]), round(.30 * size[1]))

    def test_list_swipe_stays_inside_box_and_card_starts_at_center(self):
        self.assertTrue(self.screen.execute(self.screen.capture(), Box(.3, .2, .8, .8), "scroll"))
        self.phone.cmd.assert_called_with("shell", "input", "swipe", 396, 1136, 396, 464, 375)
        self.assertTrue(self.screen.execute(self.screen.capture(), CARD, "play"))
        self.phone.cmd.assert_called_with("shell", "input", "swipe", 432, 1248, 432, 1008, 165)

    def test_animation_outside_allowed_but_modal_changed_or_blank_target_vetoed(self):
        frame = self.screen.capture()
        self.phone.pixels[:20] = 200
        self.assertTrue(self.screen.execute(frame, BUTTON, "tap"))
        for region, value in [(np.s_[650:740, 260:450], 220), (np.s_[:500], 230),
                              (np.s_[:], 35)]:
            frame = self.screen.capture()
            self.phone.pixels[region] = value
            self.assertFalse(self.screen.execute(frame, BUTTON, "tap"))
        self.assertFalse(self.screen.execute(self.screen.capture(), BUTTON, "tap"))
        self.phone.act.assert_called_once()

    def test_role_checked_before_model_and_again_on_fresh_frame(self):
        def require_owner(frame):
            if frame.image[0, 0, 0] != 100:
                raise Unrecognized("wrong role")

        screen = Screen(self.phone, self.stop, 150, check_frame=require_owner)
        frame = screen.capture()
        self.phone.pixels[0, 0] = 20  # Outside the target and below the global change threshold.
        with self.assertRaisesRegex(Unrecognized, "wrong role"):
            screen.execute(frame, BUTTON, "tap")
        with self.assertRaisesRegex(Unrecognized, "wrong role"):
            screen.capture()
        self.phone.act.assert_not_called()

    def test_invalid_boxes_never_reach_adb(self):
        for box, gesture in [(None, "tap"), (Box(0, 0, 1, 1), "tap"),
                             (Box(.5, .3, .1, .4), "tap"), (Box(.1, .2, .3, .201), "tap"),
                             (BUTTON._replace(top=float("nan")), "tap"),
                             (BUTTON._replace(right=1.1), "tap"), (BUTTON._replace(top=False), "tap"),
                             (BUTTON, "scroll"), (Box(.2, 0, .4, .1), "play"),
                             (BUTTON, "play"), (BUTTON, "open_app")]:
            with self.subTest(box=box, gesture=gesture), self.assertRaises(Unrecognized):
                self.screen.execute(self.screen.capture(), box, gesture)
        self.phone.act.assert_not_called()

    def test_cancelled_or_lost_foreground_during_recheck(self):
        frame = self.screen.capture()
        with patch.object(self.phone, "check_game", side_effect=[None, RuntimeError()]):
            with self.assertRaises(Unrecognized):
                self.screen.execute(frame, BUTTON, "tap")
        frame = self.screen.capture()
        with patch.object(self.phone, "check_game", side_effect=self.stop.set):
            with self.assertRaises(Unrecognized):
                self.screen.execute(frame, BUTTON, "tap")
        with self.assertRaises(Unrecognized):
            self.screen.capture()
        self.phone.act.assert_not_called()

    def test_foreground_change_during_capture_blocks_upload(self):
        self.phone.foreground.side_effect = ["jp.co.asobism.drapoker", "other"]
        with self.assertRaises(Unrecognized):
            self.screen.capture()
        self.phone.image.assert_called_once()
        self.phone.act.assert_not_called()

    def _during_final_foreground(self, interrupt):
        def foreground():
            if self.phone.act.called:
                interrupt()
            return "jp.co.asobism.drapoker"

        self.phone.foreground.side_effect = foreground

    def test_delayed_final_foreground_discards_card_but_allows_fresh_decision(self):
        def delay():
            self.time += 5

        self._during_final_foreground(delay)
        self.assertFalse(self.screen.execute(self.screen.capture(), CARD, "play"))
        self.assertEqual(self.time, 105)
        self.assertFalse(any(c.args[:2] == ("shell", "input") for c in self.phone.cmd.call_args_list))
        self.phone.foreground.side_effect = None
        self.assertTrue(self.screen.execute(self.screen.capture(), CARD, "play"))
        self.assertEqual(self.phone.cmd.call_args.args[:3], ("shell", "input", "swipe"))

    def test_stop_during_final_foreground_prevents_swipe(self):
        self._during_final_foreground(self.stop.set)
        with self.assertRaises(Unrecognized):
            self.screen.execute(self.screen.capture(), CARD, "play")
        self.assertTrue(self.stop.is_set())
        self.assertFalse(any(c.args[:2] == ("shell", "input") for c in self.phone.cmd.call_args_list))

    def test_keyboard_must_be_verifiably_hidden_before_upload(self):
        for status in (b"mInputShown=true", b"mInputShown=false mInputShown=true",
                       b"mInputShown=unknown", b"", TimeoutError()):
            self.phone.cmd.side_effect = [status]
            with self.subTest(status=status), self.assertRaises(Unrecognized):
                self.screen.capture()
            self.phone.cmd.assert_called_with("shell", "dumpsys", "input_method")
        self.phone.act.assert_not_called()

    def test_age_includes_screenshot_and_foreground_roundtrips(self):
        def slow_image():
            self.time += 2
            return self.phone.pixels.copy()

        self.phone.image.side_effect = slow_image
        first = self.screen.capture()
        self.assertEqual((first.captured, first.received), (100, 102))
        self.assertFalse(self.screen.execute(first, CARD, "play"))
        frame = self.screen.capture()
        self.time += 9
        self.assertFalse(self.screen.execute(frame, BUTTON, "tap"))
        self.time = 149
        with self.assertRaises(Unrecognized):
            self.screen.capture()
        self.phone.act.assert_not_called()

    def test_invalid_observations_and_changed_geometry(self):
        frame = self.screen.capture()
        for bad in ({"package": "other"}, {"seq": True}, {"seq": 0}, {"width": 720},
                    {"image": np.zeros((2400, 1080, 3), np.uint8)},
                    {"image": np.zeros((1600, 720), np.uint8)}):
            with self.subTest(keys=bad.keys()), patch.object(self.phone, "observe", return_value=frame):
                with patch.multiple(frame, **{"seq": 2, **bad}), self.assertRaises(Unrecognized):
                    self.screen.capture()
        self.phone.act.assert_not_called()

    def test_superseded_sequence_gap_and_replayed_frame(self):
        old = self.screen.capture()
        current = self.screen.capture()
        with self.assertRaises(Unrecognized):
            self.screen.execute(old, BUTTON, "tap")
        self.assertTrue(self.screen.execute(current, BUTTON, "tap"))
        with self.assertRaises(Unrecognized):
            self.screen.execute(current, BUTTON, "tap")
        current = self.screen.capture()
        self.phone.observe()  # a second controller
        with self.assertRaises(Unrecognized):
            self.screen.execute(current, BUTTON, "tap")
        self.phone.act.assert_called_once()

    def test_failed_unknown_or_malformed_ack_is_terminal(self):
        for result in (None, {"seq": 2}, {"seq": True}, {"seq": 4}, TimeoutError()):
            phone = Phone()
            phone.act.side_effect = [result]
            screen = Screen(phone, self.stop, 150)
            with self.subTest(result=result), self.assertRaises(Unrecognized):
                screen.execute(screen.capture(), BUTTON, "tap")
            with self.assertRaises(Unrecognized):
                screen.capture()
            phone.act.assert_called_once()
