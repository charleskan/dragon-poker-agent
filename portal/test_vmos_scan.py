"""Exercise agent tool calls, the stored catalogue and another player's stage picker."""
from datetime import timedelta
from threading import Event
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from drapo.registration import Unrecognized
from drapo.vision_agent import RecoveryDecision, VisionError
from .jobs import Runner, catalogue_for, validate_choice
from .menu_session import NavigationIncomplete
from .models import Job, Tenant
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
        self.job = Job.objects.create(tenant=self.a, action="events", execution="first")
        v.runner.tenant, v.runner.job_id, v.runner.execution = self.a, self.job.pk, self.job.execution
        v.runner.current = {}
        v.runner._visit_result = Runner._visit_result.__get__(v.runner)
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
        self.a.refresh_from_db()
        self.assertEqual(self.a.activities, self.visit.activities)
        self.assertEqual(self.visit.runner.current["tierCount"], 4)
        self.assertEqual(self.visit.runner.current["runnableTierCount"], 2)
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

    def test_difficulty_order_survives_reordered_json_object(self):
        data = {}
        record(data, self.report(tier("EX+", 120), tier("初", 5), until=self.until).event)
        scan = activity_snapshot(data, "12")
        scan["events"] = dict(reversed(scan["events"].items()))
        self.a.activities = scan
        self.assertEqual([q.difficulty for q in catalogue_for(self.a).values() if q.event], ["EX+", "初"])

    def test_interrupted_scan_saves_before_next_decision_and_rejects_replaced_worker(self):
        self.agent.side_effect = [self.report(tier("EX", 30), until=self.until), UnsafeMenu("stop")]
        with self.assertRaises(UnsafeMenu):
            scan(self.visit)
        self.a.refresh_from_db()
        self.assertEqual(self.a.activities["observations"][0]["levels"], [tier("EX", 30)])
        self.assertEqual(self.a.activities["exploring"], [[self.title, self.until]])
        Job.objects.filter(pk=self.job.pk).update(execution="replacement")
        self.visit.activities = {}
        with self.assertRaises(Unrecognized):
            self.visit.checkpoint_scan()
        self.a.refresh_from_db()
        self.assertTrue(self.a.activities["observations"])
        Job.objects.filter(pk=self.job.pk).update(active=False)
        resumed = Job.objects.create(tenant=self.a, action="events", execution="second")
        self.visit.runner.job_id, self.visit.runner.execution = resumed.pk, resumed.execution
        self.visit.runner.tenant = resumed.tenant
        self.visit.activities = None
        self.agent.side_effect = [self.report(tier("初", 5), title="Next", until=self.until), tool("finish")]
        scan(self.visit)
        self.a.refresh_from_db()
        self.assertEqual(len(self.a.activities["keys"]), 2)
        self.assertFalse(self.a.activities.get("exploring"))
        self.visit.memory.version = "13"
        self.assertEqual(self.visit.prior_activities, {})

    def test_partial_readings_survive_retries_and_merge_without_losing_known_fields(self):
        self.agent.side_effect = [
            self.report(tier("EX", None, "unknown"), until="4 days"), tool("stop"),
        ]
        with self.assertRaises(NavigationIncomplete):
            scan(self.visit)
        self.a.refresh_from_db()
        self.assertEqual(self.a.activities["observations"][0]["levels"], [tier("EX", None, "unknown")])
        self.assertEqual(self.visit.runner.current["tierCount"], 1)
        self.assertEqual(self.visit.runner.current["runnableTierCount"], 0)
        self.agent.side_effect = [self.report(tier("EX", 12, "unknown"), until=self.until),
                                  self.report(tier("EX", None)), tool("finish")]
        scan(self.visit)
        self.assertIn("EX", self.agent.call_args_list[2].kwargs["goal"])
        self.assertEqual(self.visit.activities["observations"][0]["levels"], [tier("EX", 12)])
        self.assertEqual(len(self.visit.activities["keys"]), 1)
        self.assertFalse(self.visit.scan_error)

    def test_undated_local_lock_is_not_overridden_by_shared_data(self):
        for t, until, access in ((self.a, self.until, "open"), (self.b, None, "locked")):
            data = {}
            record(data, self.report(tier("EX", 20, access), until=until).event)
            t.activities = activity_snapshot(data, "12")
            t.save()
        self.assertFalse(any(q.event for q in catalogue_for(self.b).values()))

    def test_refresh_retires_unseen_editions_of_the_same_title(self):
        data = {}
        record(data, self.report(tier("OLD", 10), until=self.until).event)
        self.a.activities = activity_snapshot(data, "12")
        newer = (timezone.now() + timedelta(days=3)).isoformat()
        self.agent.side_effect = [self.report(tier("NEW", 20), until=newer), tool("finish")]
        scan(self.visit)
        self.assertEqual([r["until"] for r in self.visit.activities["rows"]], [newer])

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

    def test_transient_failures_reobserve_without_losing_saved_events(self):
        self.agent.side_effect = [
            self.report(tier("EX", 20), until=self.until),
            VisionError("unavailable", called=True), VisionError("timeout", called=True),
            tool("finish"),
        ]
        scan(self.visit)
        self.assertTrue(self.visit.scan_home)
        self.assertEqual(self.visit.pause.call_count, 2)
        self.assertIn("EX", self.agent.call_args.kwargs["goal"])
        self.assertEqual(len(self.visit.activities["keys"]), 1)
        self.assertFalse(self.visit.phone.actions)

    def test_no_retry_when_no_request_could_be_sent(self):
        self.agent.side_effect = VisionError("unavailable", called=False)
        with self.assertRaises(NavigationIncomplete):
            scan(self.visit)
        self.agent.assert_called_once()

    def test_explicit_stop_ends_scan_without_retry(self):
        self.agent.return_value = tool("stop")
        with self.assertRaises(NavigationIncomplete):
            scan(self.visit)
        self.agent.assert_called_once()
        self.visit.pause.assert_not_called()
        self.assertFalse(self.visit.phone.actions)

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
        self.assertTrue(self.visit.memory.recommend.called)
        self.visit.memory.learn.assert_not_called()
        self.assertEqual(len(self.visit.activities["keys"]), 1)
