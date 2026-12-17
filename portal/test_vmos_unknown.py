from unittest.mock import Mock, patch

from django.test import SimpleTestCase
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.jev import Decision
from drapo.registration import Unrecognized
from drapo.vision_agent import VisionError
from .vmos_unknown import consult


class PassiveUnknown(SimpleTestCase):
    def setUp(self):
        self.phone, self.log, self.identity = Mock(), Mock(), Mock()
        self.phone.cmd.return_value = b"mInputShown=false"
        self.identity.owns.return_value = True
        self.image = np.full((1200, 540, 3), 180, dtype=np.uint8)
        self.image[500:600, 100:440] = 20
        self.frame = Frame(self.image, PACKAGE, 1080, 2400, 1)
        self.local = self.enterContext(patch("portal.vmos_unknown.recognize", return_value=[]))
        self.rects = self.enterContext(patch("portal.vmos_unknown.rectangles", return_value=[]))
        self.agent = self.enterContext(patch("drapo.vision_agent.decide"))

    def ask(self):
        answer = consult(self.phone, self.frame, self.identity, self.log, phase="sync")
        self.phone.act.assert_not_called()
        return answer

    def test_unknown_keeps_predecision_frame_and_never_sends_name(self):
        def model(safe, actions, *, phase):
            self.assertEqual(phase, "sync")
            self.assertEqual(actions, set())
            self.log.unknown.assert_called_once()
            self.assertIs(self.log.unknown.call_args.kwargs["image"], safe)
            self.assertFalse(safe[:70, :136].any())
            self.assertEqual(safe[550, 200, 0], 20)
            return Decision("wait", .95, 0, None)
        self.agent.side_effect = model
        self.assertEqual(self.ask(), "wait")
        self.assertEqual(self.log.decision.call_args.kwargs["outcome"], "waiting")

    def test_risk_or_failure_ends_without_acting(self):
        self.agent.side_effect = [Decision("stop", .99, 0, None), VisionError("timeout", called=True)]
        for reason in ("risk", "timeout"):
            self.assertEqual(self.ask(), "stop")
            self.assertEqual(self.log.decision.call_args.kwargs["reason"], reason)

    def test_protected_context_keeps_no_pixels(self):
        self.local.return_value = [{"text": "パスワード"}]
        self.assertEqual(self.ask(), "stop")
        self.local.return_value = []
        self.phone.cmd.return_value = b"mInputShown=true"
        self.assertEqual(self.ask(), "stop")
        self.phone.cmd.return_value = b"mInputShown=false"
        self.identity.owns.return_value = False
        self.assertEqual(self.ask(), "stop")
        self.assertTrue(all(c.kwargs["image"] is None for c in self.log.unknown.call_args_list))
        self.agent.assert_not_called()

    def test_known_loading_needs_no_agent(self):
        self.local.return_value = [{"text": "Loading"}]
        self.assertEqual(self.ask(), "wait")
        self.log.unknown.assert_not_called()
        self.agent.assert_not_called()

    def test_sensitive_history_withholds_both_images(self):
        self.local.side_effect = [[], [{"text": "パスワード"}]]
        with patch("portal.vmos_unknown.observe_menu") as observer:
            self.assertEqual(consult(self.phone, self.frame, self.identity, self.log, previous=self.image.copy(),
                                     elapsed_ms=500, last_action="dungeon"), "stop")
            observer.assert_not_called()
        self.log.unknown.assert_called_once_with("menu", image=None)
        self.agent.assert_not_called()

    def test_failed_local_read_never_sends_pixels(self):
        self.local.side_effect = Unrecognized("could not read")
        with patch("portal.vmos_unknown.observe_menu") as observer:
            self.assertEqual(self.ask(), "unknown")
            observer.assert_not_called()
        self.log.unknown.assert_called_once_with("sync")
        self.agent.assert_not_called()
