"""Exercise agent tool calls, the stored catalogue and another player's stage picker."""
from datetime import timedelta
from threading import Event
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from drapo.vision_agent import RecoveryDecision
from .jobs import catalogue_for, validate_choice
from .models import Tenant
from .menus import UnsafeMenu
from .test_vmos_navigation import Phone, screen
from .vmos_scan import activity_snapshot, record, scan
from .vmos_visit import VmosVisit


def tool(name, **kwargs):
    return RecoveryDecision(name, None, None, None, **kwargs)


def tier(name, cost, access="open"):
    return dict(name=name, stp=cost, access=access)


@override_settings(CLOUD=True)
class AgentScan(TestCase):
    def setUp(self):
        self.until = (timezone.now() + timedelta(days=1)).isoformat()
        self.title = "天空 ✨ EX / 冒険 – second half #42"
        self.a, self.b = [Tenant.objects.create(name=n, provider="vmos",
                           handover={"vmos": {"installed_code": 12}}) for n in ("A", "B")]
        self.visit = VmosVisit(Mock(), Mock(), events_only=True)
        v = self.visit
        v.guard, v.sequence, v.runner = Event(), None, Mock()
        v.memory, v.pause = Mock(version="12"), Mock()
        v.phone = Phone(*(screen(banner=i) for i in [90,90,20,130,130,130,130,130,90]))
        self.agent = self.enterContext(patch("drapo.vision_agent.recover"))
        self.enterContext(patch("portal.menu_session.recognize", side_effect=AssertionError("OCR")))
        self.enterContext(patch("portal.vmos_visit.read_menu", side_effect=AssertionError("Jev")))

    def report(self, *levels, title=None, until=None):
        return tool("record_event", event=dict(title=title or self.title, until=until, levels=list(levels)))

    def test_no_ocr_free_navigation_reordering_and_cross_account_visibility(self):
        self.agent.side_effect = [
            tool("tap", points=(300, 600)), tool("wait"), self.report(until=self.until),
            self.report(tier("EX+", 120), tier("初", 5), tier("VIP", 9, "locked")),
            self.report(tier("初", 5), tier("hidden", None, "unknown")),
            tool("back"), tool("finish"),
        ]
        scan(self.visit)
        self.assertEqual([a["op"] for _, a in self.visit.phone.actions], ["tap", "back"])
        self.assertIn("EX+", self.agent.call_args.kwargs["goal"])
        self.assertEqual(len(self.visit.activities["keys"]), 2)
        self.assertEqual(len(self.visit.activities["observations"][0]["levels"]), 4)
        self.a.activities = self.visit.activities
        self.a.save()
        mine = [q for q in catalogue_for(self.a).values() if q.event]
        self.assertEqual([(q.difficulty, q.stp) for q in mine], [("EX+",120), ("初",5)])
        shared = [q for q in catalogue_for(self.b).values() if q.event]
        self.assertEqual({q.difficulty for q in shared}, {"EX+", "初", "VIP"})
        self.assertFalse(self.b.activities)
        self.assertNotIn("locked", str(self.a.activities["public"]))
        q = shared[0]
        validate_choice(self.b, dict(id=q.key, count=1, sp="off", deckGroup=2, spGroup=1), live=True)
        self.b.handover["vmos"]["installed_code"] = 13
        self.assertFalse(any(q.event for q in catalogue_for(self.b).values()))

    def test_other_player_cannot_override_local_lock_or_expiry(self):
        for t, state in ((self.a,"open"), (self.b,"locked")):
            data = {}
            record(data, self.report(tier("EX", 20, state), until=self.until).event)
            record(data, self.report(tier("Past", 2), title="Old", until="2020-02-01T10:00:00+09:00").event)
            t.activities = activity_snapshot(data, "12")
            t.save()
        self.assertFalse(any(q.event and not q.expired() for q in catalogue_for(self.b).values()))
        self.b.activities = {}
        self.assertEqual([q.difficulty for q in catalogue_for(self.b).values() if q.event], ["EX"])

    def test_missing_end_time_cannot_invent_an_open_stage(self):
        self.agent.side_effect = [self.report(tier("EX", 123)), tool("finish")]
        scan(self.visit)
        self.assertFalse(self.visit.activities["keys"])
        self.assertTrue(self.visit.scan_error)

    def test_bad_date_can_be_corrected_without_a_gesture(self):
        self.agent.side_effect = [self.report(until="tomorrow"), self.report(tier("EX", 101), until=self.until),
                                  tool("finish")]
        scan(self.visit)
        self.assertIn("Invalid end time", self.agent.call_args_list[1].kwargs["goal"])
        self.assertEqual(len(self.visit.activities["keys"]), 1)
        self.assertFalse(self.visit.phone.actions)

    def test_unacknowledged_input_does_not_repeat(self):
        self.visit.phone.act = Mock(return_value=None)
        self.agent.return_value = tool("tap", points=(300, 600))
        with self.assertRaises(UnsafeMenu):
            scan(self.visit)
        self.visit.phone.act.assert_called_once()

    def test_repeated_difficulty_screen_uses_catalogue_not_a_saved_swipe(self):
        self.visit.memory.recommend.return_value = ("swipe", "menu", None, (400, 700, 400, 200), "old")
        self.visit.memory.hint.return_value = "Event list leads to difficulties."
        self.visit.phone = Phone(*(screen(banner=100) for _ in range(9)))
        report = self.report(tier("EX", 24), until=self.until)
        self.agent.side_effect = [report, tool("swipe", points=(400, 700, 400, 200)),
                                  report, tool("back"), tool("finish")]
        scan(self.visit)
        self.assertEqual([a["op"] for _, a in self.visit.phone.actions], ["swipe", "back"])
        self.assertEqual(self.agent.call_count, 5)
        self.assertIn("unchanged", self.agent.call_args_list[2].kwargs["goal"])
        self.assertIn("No new catalogue", self.agent.call_args_list[3].kwargs["goal"])
        self.assertIn("EX", self.agent.call_args_list[3].kwargs["goal"])
        self.assertIn("Event list", self.agent.call_args_list[3].kwargs["hint"])
        self.visit.memory.recommend.assert_not_called()
        self.visit.memory.learn.assert_not_called()
        self.assertEqual(len(self.visit.activities["keys"]), 1)
