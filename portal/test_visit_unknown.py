"""Only an unresolved Jev menu can ask Gemini for passive advice."""
from threading import Event
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from drapo.jev import JevError
from .menus import UnsafeMenu
from .test_vmos_navigation import Phone, decision, screen
from .vmos_route import NavigationIncomplete
from .vmos_unknown import consult
from .vmos_visit import VmosVisit


class VisitUnknown(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        self.read = self.enterContext(patch("portal.vmos_visit.read_menu"))
        self.consult = self.enterContext(patch("portal.vmos_unknown.consult", return_value="wait"))
        self.v = v = VmosVisit(Mock(), Mock())
        v.phone = Phone(screen(banner=32), screen(banner=88), screen(banner=170))
        v.sequence, v.guard = None, Event()
        v.runner, v.memory, v.rental, v.pause = Mock(), Mock(), Mock(), Mock()
        v.identity.owns.return_value = True

    def test_only_unknown_is_escalated_with_the_same_frame_and_phase(self):
        v = self.v
        self.read.return_value = decision("unknown")
        frame = v.capture()
        result = v.menu(frame, goal="Read the menu.", options={"home": ("Home lobby.", None)}, phase="events")
        self.assertEqual(result.choice, "wait")
        self.assertIsNone(result.box)
        self.consult.assert_called_once_with(v.phone, frame, v.identity, v.runner.screen_log,
                                             phase="events", after_jev=True)
        self.assertEqual(v.phone.seq, 1)
        self.assertFalse(v.phone.actions)

    def test_advice_wait_requires_jev_to_find_the_button_on_a_new_frame(self):
        v = self.v
        self.read.side_effect = [decision("home"), decision("unknown"), decision("special", (314, 949))]
        v.login()
        v.open_special()
        self.consult.assert_called_once()
        self.assertEqual(self.read.call_args.args[0][600, 0, 0], 88)
        self.assertEqual(v.phone.actions, [(2, dict(op="tap", x=628, y=1898))])
        v.memory.record.assert_not_called()

    def test_second_unknown_in_one_step_ends_the_visit_without_a_second_consultation(self):
        self.read.side_effect = [decision("home"), decision("unknown"), decision("wait"), decision("unknown")]
        self.v.login()
        with self.assertRaises(NavigationIncomplete):
            self.v.open_special()
        self.consult.assert_called_once()
        self.assertFalse(self.v.phone.actions)
        self.v.memory.record.assert_not_called()

    def test_each_new_step_can_ask_once_after_the_previous_step_was_confirmed(self):
        self.read.side_effect = [decision("unknown"), decision("home"),
                                 decision("unknown"), decision("special", (288, 960))]
        self.v.login()
        self.v.open_special()
        self.assertEqual(self.consult.call_count, 2)
        self.assertEqual(self.v.phone.actions, [(3, dict(op="tap", x=576, y=1920))])

    def test_unavailable_gemini_ends_an_owned_step_without_input(self):
        self.read.return_value = decision("unknown")
        self.consult.side_effect = consult
        with (patch("portal.vmos_unknown.recognize", return_value=[]),
              patch("portal.vmos_unknown.choose", side_effect=JevError("offline")) as gemini,
              self.assertRaises(NavigationIncomplete)):
            self.v.login()
        gemini.assert_called_once()
        phase, image, actions = gemini.call_args.args
        self.assertEqual((phase, actions), ("menu", set()))
        self.assertFalse(image[:71, :137].any())
        self.assertFalse(self.v.phone.actions)
        self.v.memory.record.assert_not_called()

    def test_risk_advice_stops_the_visit(self):
        self.read.return_value = decision("unknown")
        self.consult.return_value = "stop"
        with self.assertRaises(UnsafeMenu):
            self.v.login()
        self.consult.assert_called_once()
        self.assertFalse(self.v.phone.actions)
        self.v.memory.record.assert_not_called()

    def test_explicit_jev_wait_or_stop_never_asks_for_other_advice(self):
        self.read.side_effect = [decision("wait"), decision("stop")]
        with self.assertRaises(UnsafeMenu):
            self.v.login()
        self.consult.assert_not_called()
        self.assertFalse(self.v.phone.actions)
