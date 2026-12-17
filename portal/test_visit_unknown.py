"""Offline VMOS inventory and event navigation, with passive unknown-screen advice."""
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.registration import Unrecognized
from .cloud_visit import CloudVisit
from .menus import UnsafeMenu
from .vmos_unknown import consult
from .vmos_visit import VmosVisit


class MenuVisit(VmosVisit):
    """Exercise VMOS unknown-screen retries independently of the V08 home controls."""
    open_special = CloudVisit.open_special
    return_from_event = CloudVisit.return_from_event


class VisitUnknown(SimpleTestCase):
    def setUp(self):
        self.log = Mock()
        self.v = v = MenuVisit(Mock(), Mock())
        v.identity.owns.return_value = True
        v.runner = SimpleNamespace(screen_log=self.log)
        v.phone, v.guard, v.pause = Mock(), Event(), Mock()
        v.move_verified = Mock(side_effect=lambda frame, menu: setattr(v, "last_action", menu.action))
        v.confirm_home, v.login = Mock(), Mock()
        v.sp, v.deck = None, []
        self.consult = self.enterContext(patch("portal.vmos_unknown.consult", return_value="wait"))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        self.enterContext(patch("portal.cloud_visit.listing", side_effect=lambda rows, now: rows))

    def screens(self, *pages):
        frames = []
        for index, page in enumerate(pages, start=1):
            image = np.full((1200, 540, 3), 12 if page == "changed" else 120, np.uint8)
            frame = Frame(image, PACKAGE, 1080, 2400, index, index / 2)
            labels = Mock(clear=[])
            labels.inventory.return_value = page
            labels.event_page.side_effect = lambda cue, context, actual=page: cue == actual
            labels.event.return_value = None
            if page in ("event_list", "collab"):
                action = "collab" if page == "event_list" else "difficulty"
                labels.event.return_value = SimpleNamespace(cue=page, action=action)
            if page == "event_list":
                labels.clear = [dict(title="活動", until="2027-01-01", status="pending")]
            if page in ("unknown", "changed"):
                labels.navigation.side_effect = Unrecognized("未能核對選單。")
            else:
                labels.navigation.side_effect = lambda cue, action, *args: SimpleNamespace(cue=cue, action=action)
            frames.append((frame, labels))
        self.v.screen = Mock(side_effect=frames)
        return [frame for frame, labels in frames]

    def test_inventory_wait_reads_new_frame_before_verified_move(self):
        frames = self.screens("unknown", "unknown", "sp", "home")
        self.v.inventory()
        self.consult.assert_called_once_with(self.v.phone, frames[1], self.v.identity, self.log, phase="sync",
                                             previous=frames[0].image, elapsed_ms=500, last_action=None)
        self.v.move_verified.assert_called_once()
        self.assertIs(self.v.move_verified.call_args.args[0], frames[2])
        self.assertIs(self.v.sp, frames[2].image)
        self.assertIs(self.v.confirm_home.call_args.args[0], frames[3])
        self.log.known.assert_called()
        self.v.phone.act.assert_not_called()

    def test_unresolved_wait_is_bounded_and_preserves_partial_result(self):
        self.screens("unknown", "unknown", "unknown")
        self.assertEqual(self.v.session(), 1)
        self.assertTrue(self.v.incomplete)
        self.assertEqual(self.v.screen.call_count, 3)
        self.consult.assert_called_once()
        self.v.move_verified.assert_not_called()
        self.log.known.assert_not_called()

    def test_model_cannot_authorize_inventory_action(self):
        for answer in ("stop", "tap"):
            with self.subTest(answer=answer):
                self.consult.return_value = answer
                self.screens("unknown", "unknown")
                with self.assertRaisesRegex(Unrecognized, "操作風險" if answer == "stop" else "卡組頁"):
                    self.v.inventory()
                self.assertEqual(self.v.screen.call_count, 2)
        self.v.move_verified.assert_not_called()
        self.v.phone.act.assert_not_called()

    def test_transient_unknown_and_failed_movement_do_not_call_agent(self):
        self.screens("unknown", "sp")
        self.v.move_verified.side_effect = Unrecognized("未收到確認")
        with self.assertRaisesRegex(Unrecognized, "未收到確認"):
            self.v.inventory()
        self.v.move_verified.assert_called_once()
        self.consult.assert_not_called()

    def test_transition_history_goes_to_local_screening_and_cannot_authorize_a_tap(self):
        frames = self.screens("unknown", "changed", "sp", "home")
        self.v.inventory()
        self.consult.assert_called_once_with(self.v.phone, frames[1], self.v.identity, self.log, phase="sync",
                                             previous=frames[0].image, elapsed_ms=500, last_action=None)
        self.v.move_verified.assert_called_once()
        self.assertIs(self.v.move_verified.call_args.args[0], frames[2])

    def test_event_observer_gets_masked_history_and_waits_for_a_new_list(self):
        frames = self.screens("home", "unknown", "changed", "event_list", "collab", "difficulty", "home")
        frames[1].image[350:500] = 30
        frames[2].image[350:500] = 150
        self.v.phone.cmd.return_value = b"mInputShown=false"
        self.consult.side_effect = consult
        with (patch("portal.vmos_unknown.recognize", return_value=[]),
              patch("portal.vmos_unknown.rectangles", return_value=[]),
              patch("portal.vmos_unknown.observe_menu", return_value="stable") as observer):
            self.v.scan()
        observer.assert_called_once()
        previous, current = observer.call_args.args
        self.assertEqual((previous[400, 200, 0], current[400, 200, 0]), (30, 150))
        self.assertFalse(previous[:71, :137].any() or current[:71, :137].any())
        self.assertEqual(observer.call_args.kwargs["last_action"], "special")
        self.assertEqual(observer.call_args.kwargs["elapsed_ms"], 500)
        self.assertEqual([c.args[0].seq for c in self.v.move_verified.call_args_list], [1, 4, 5, 6])

    def test_ownership_change_or_unsafe_labels_are_not_sent(self):
        self.screens("unknown")
        self.v.identity.owns.return_value = False
        with self.assertRaises(Unrecognized):
            self.v.inventory()
        self.v.screen = Mock(side_effect=Unrecognized("付款"))
        with self.assertRaisesRegex(Unrecognized, "付款"):
            self.v.scan()
        self.consult.assert_not_called()
        self.v.move_verified.assert_not_called()

    def test_event_wait_cannot_repeat_an_earlier_move(self):
        for index in range(5):
            with self.subTest(index=index):
                self.consult.reset_mock()
                self.v.move_verified.reset_mock()
                self.v.last_action = None
                menus = ["home", "event_list", "collab", "difficulty", "home"]
                frames = self.screens(*menus[:index], "unknown", "unknown", *menus[index:])
                self.v.scan()
                self.consult.assert_called_once_with(self.v.phone, frames[index+1], self.v.identity, self.log,
                                                     phase="events", previous=frames[index].image,
                                                     elapsed_ms=500, last_action=(None, "special", "collab",
                                                                                 "difficulty", "home")[index])
                moves = [(c.args[0].seq, c.args[1].cue) for c in self.v.move_verified.call_args_list]
                expected = [(n + (2 if n > index else 0), name) for n, name in enumerate(menus[:-1], 1)]
                self.assertEqual(moves, expected)
                self.assertEqual(self.v.activities["events"], {})
                self.assertTrue(self.v.scan_home)
                self.assertEqual(self.v.screen.call_count, len(menus) + 2)
        self.v.phone.act.assert_not_called()

    def test_unknown_detail_keeps_current_list_without_claiming_a_playable_tier(self):
        self.v.events_only = True
        self.consult.return_value = "unknown"
        self.screens("home", "event_list", "unknown", "unknown")
        self.assertEqual(self.v.session(), 1)
        self.assertEqual(self.v.activities["rows"][0]["title"], "活動")
        self.assertFalse(self.v.activities["keys"])
        self.assertEqual(self.v.scan_stage, "collab")
        self.assertIn("未能確認已返回角色首頁", self.v.scan_error)
        self.assertFalse(self.v.scan_home)
        self.assertEqual(self.v.move_verified.call_count, 2)
        self.consult.assert_called_once()

    def test_unknown_before_any_list_preserves_previous_results(self):
        self.v.events_only = True
        self.consult.return_value = "unknown"
        self.screens("home", "unknown", "unknown")
        self.assertEqual(self.v.session(), 1)
        self.assertIsNone(self.v.activities)
        self.assertEqual(self.v.scan_stage, "event_list")
        self.assertIn("清單", self.v.scan_error)
        self.v.move_verified.assert_called_once()

    def test_explicit_risk_stops_the_whole_visit_even_after_list_read(self):
        self.v.events_only = True
        self.consult.return_value = "stop"
        self.screens("home", "event_list", "unknown", "unknown")
        with self.assertRaises(UnsafeMenu):
            self.v.session()
        self.assertEqual(self.v.move_verified.call_count, 2)
        self.v.confirm_home.assert_not_called()

    def test_protected_inventory_does_not_fall_through_to_partial_success(self):
        self.v.screen = Mock(side_effect=UnsafeMenu("受保護畫面。"))
        with self.assertRaises(UnsafeMenu):
            self.v.session()
        self.consult.assert_not_called()
        self.v.move_verified.assert_not_called()

    def test_no_retry_on_legacy_visits_or_without_logging(self):
        for visit in (self.v, CloudVisit(Mock(), Mock())):
            self.screens("unknown")
            visit.screen = self.v.screen
            visit.runner = SimpleNamespace(screen_log=None if visit is self.v else self.log)
            with self.assertRaisesRegex(Unrecognized, "卡組頁"):
                visit.inventory()
            visit.screen.assert_called_once()
        self.consult.assert_not_called()
