"""Pre-navigation only. Synthetic frames and a mocked read-only advisor."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.device import Frame, PACKAGE
from drapo.jev import Decision
from drapo.quests import CATALOGUE
from drapo.registration import Unrecognized
from .cloud_vision import connect
from .vmos_route import V08Route
from .vmos_unknown import consult


STAGE = ("stage", dict(op="tap", x=700, y=569))
HOME = ("dungeon", dict(op="tap", x=177, y=1932))


class V08PreNavigationTests(SimpleTestCase):
    def setUp(self):
        self.stop, self.phone, self.log = Mock(), Mock(), Mock()
        self.stop.is_set.return_value = False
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

    def test_connect_attaches_the_job_screen_log(self):
        args = SimpleNamespace(identity=self.identity, screen_log=self.log, quest_entry=CATALOGUE["grass"])
        runner = Mock()
        runner.tenant.provider = "vmos"
        with patch("portal.cloud_vision.Memory"):
            connect(runner, args, None)
        self.assertIsInstance(args.calibrated, V08Route)
        self.assertIs(args.visual_route.screen_log, self.log)

    def test_wait_only_on_stable_unknown_then_require_two_new_stage_frames(self):
        frames = self.screens(STAGE, None, None, None, STAGE, STAGE)
        frames[1].image.fill(155)
        self.prepare()
        self.assertEqual(self.phone.observe.call_count, 6)
        self.consult.assert_called_once()
        phone, frame, identity, log = self.consult.call_args.args
        self.assertIs(phone, self.phone)
        self.assertIs(identity, self.identity)
        self.assertIs(log, self.log)
        self.assertEqual(self.consult.call_args.kwargs, {"phase": "menu"})
        self.assertEqual((frame.seq, frame.image.shape), (4, (1200, 540, 3)))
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
        self.log.unknown.assert_called_once_with("menu", image=image)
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
        self.phone.act.assert_called_once_with(HOME[1], frame=frames[1])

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
