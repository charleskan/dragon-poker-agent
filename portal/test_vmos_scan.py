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
from .scan_cache import fingerprint
from .scan_stars import star_conflict
from .screen_log import ScreenLog
from .test_vmos_navigation import Phone, screen
from .vmos_scan import activity_snapshot, record, scan, scan_family
from .vmos_visit import VmosVisit
from .visual_memory import Memory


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

    @property
    def evidence(self):
        return self.visit.runner.current["scan_observations"]

    def track_scan(self):
        self.visit.runner.track_memory = True

    def test_no_ocr_free_navigation_reordering_and_cross_account_visibility(self):
        self.visit.runner.screen_log.counts = {}
        self.agent.side_effect = [
            tool("tap", points=(300, 600)), tool("wait"), self.report(until=self.until),
            self.report(tier("EX+", 120), tier("初", 5), tier("VIP", 9, "locked")),
            self.report(tier("初", 5), tier("hidden", None, "unknown")),
            tool("back"), tool("finish"),
        ]
        scan(self.visit)
        self.assertEqual(self.visit.runner.screen_log.counts["title_reports"], 1)
        self.assertEqual(self.visit.runner.screen_log.counts["tier_reports"], 2)
        self.assertIn('"checked"', self.agent.call_args.kwargs["goal"])
        self.assertEqual([a["op"] for _, a in self.visit.phone.actions], ["tap", "back"])
        self.assertIn("EX+", self.agent.call_args.kwargs["goal"])
        self.assertEqual(len(self.visit.activities["keys"]), 4)
        self.assertEqual(len(self.visit.activities["observations"][0]["levels"]), 4)
        self.a.refresh_from_db()
        self.assertEqual(self.a.activities, self.visit.activities)
        self.assertEqual(self.visit.runner.current["tierCount"], 4)
        self.assertNotIn("scan_observations", self.visit.runner.current)
        self.assertEqual(self.visit.runner.current["runnableTierCount"], 4)
        mine = [q for q in catalogue_for(self.a).values() if q.event]
        self.assertEqual([(q.difficulty, q.stp) for q in mine], [("EX+",120), ("初",5), ("VIP", 9), ("hidden", None)])
        shared = [q for q in catalogue_for(self.b).values() if q.event]
        self.assertEqual({q.difficulty for q in shared}, {"EX+", "初", "VIP", "hidden"})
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
        self.track_scan()
        self.agent.side_effect = [self.report(tier("EX", 30), until=self.until), UnsafeMenu("stop")]
        with self.assertRaises(UnsafeMenu):
            scan(self.visit)
        self.assertFalse(self.evidence["complete"])
        self.assertFalse(self.evidence["home"])
        self.assertTrue(self.evidence["error"])
        self.a.refresh_from_db()
        self.assertEqual(self.a.activities["observations"][0]["levels"], [tier("EX", 30)])
        self.assertEqual(self.a.activities["exploring"], [[self.title, self.until, ["EX"]]])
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
        self.assertEqual(self.visit.runner.current["runnableTierCount"], 1)
        self.agent.side_effect = [self.report(tier("EX", 12, "unknown"), until=self.until),
                                  self.report(tier("EX", None)), tool("finish")]
        scan(self.visit)
        self.assertIn("EX", self.agent.call_args_list[2].kwargs["goal"])
        self.assertEqual(self.visit.activities["observations"][0]["levels"], [tier("EX", 12)])
        self.assertEqual(len(self.visit.activities["keys"]), 1)
        self.assertFalse(self.visit.scan_error)

    def test_undated_local_lock_is_private_and_selection_uses_local_data(self):
        for t, until, access in ((self.a, self.until, "open"), (self.b, None, "locked")):
            data = {}
            record(data, self.report(tier("EX", 20, access), until=until).event)
            t.activities = activity_snapshot(data, "12")
            t.save()
        local, = (q for q in catalogue_for(self.b).values() if q.event)
        self.assertIsNone(local.until)
        self.assertNotIn("locked", str(self.b.activities["public"]))

    def test_refresh_retires_unseen_editions_of_the_same_title(self):
        data = {}
        record(data, self.report(tier("OLD", 10), until=self.until).event)
        self.a.activities = activity_snapshot(data, "12")
        newer = (timezone.now() + timedelta(days=3)).isoformat()
        self.agent.side_effect = [self.report(tier("NEW", 20), until=newer), tool("finish")]
        scan(self.visit)
        self.assertEqual([r["until"] for r in self.visit.activities["rows"]], [newer])

    def test_game_decides_entry_even_when_observation_is_locked_or_past(self):
        for t, state in ((self.a,"open"), (self.b,"locked")):
            data = {}
            record(data, self.report(tier("EX", 20, state), until=self.until).event)
            record(data, self.report(tier("Past", 2), title="Old", until="2020-02-01T10:00:00+09:00").event)
            t.activities = activity_snapshot(data, "12")
            t.save()
        self.assertEqual([q.difficulty for q in catalogue_for(self.b).values() if q.event], ["EX", "Past"])
        self.b.activities = {}
        self.assertEqual([q.difficulty for q in catalogue_for(self.b).values() if q.event], ["EX", "Past"])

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

    def test_batch_is_saved_before_gesture_and_before_wait_or_finish(self):
        reports = (self.report(tier("初", 5)).event, self.report(tier("上", 8), title="Next").event)
        def replies():
            yield tool("tap", points=(200, 500), events=reports)
            self.a.refresh_from_db()
            self.assertEqual(len(self.a.activities["keys"]), 2)
            yield tool("wait", ms=500, events=(self.report(tier("鬼", 10)).event,))
            self.a.refresh_from_db()
            self.assertEqual(len(self.a.activities["keys"]), 3)
            yield tool("finish", events=(self.report(tier("竜", 15)).event,))
        self.agent.side_effect = replies()
        scan(self.visit)
        self.assertEqual(len(self.visit.phone.actions), 1)
        self.assertEqual(len(self.visit.activities["keys"]), 4)
        self.assertEqual(self.agent.call_count, 3)

    def test_reread_keeps_first_observation_per_source(self):
        self.track_scan()
        report = self.report(tier("初", 5)).event
        cached = self.report(tier("初", 5, "unknown")).event
        self.agent.side_effect = [tool("finish", events=(report, report))]
        with patch("portal.vmos_scan.ScanCache.lookup", return_value=[cached]):
            scan(self.visit)
        stage, = self.visit.activities["keys"]
        self.assertEqual([(r["stage"], r["source"], r["access"]) for r in self.evidence["rows"]],
                         [(stage, "cache", "unknown"), (stage, "model", "open")])

    def test_public_scan_replay_skips_only_unchanged_screens(self):
        self.track_scan()

        def run(tenant, banners, decisions):
            self.agent.reset_mock()
            self.agent.side_effect = decisions
            v = self.visit
            if tenant != v.runner.tenant:
                job = Job.objects.create(tenant=tenant, action="events", execution="peer")
                v.runner.tenant, v.runner.job_id, v.runner.execution = tenant, job.pk, job.execution
            counts = {}
            v.runner.screen_log.counts = counts
            v.memory = Memory(tenant, counts)
            v.phone = Phone(*(screen(banner=i) for i in banners))
            v.sequence = None
            scan(v)
            v.memory.flush()
            self.assertTrue(v.activities["complete"])
            self.assertEqual([a["op"] for _, a in v.phone.actions], ["tap", "swipe", "back"])
            self.assertTrue(all(len(call.args[0]) == 1 for call in self.agent.call_args_list))
            return counts

        first = self.report(tier("初", 5, "locked")).event
        second = self.report(tier("竜", 10)).event
        tap = tool("tap", points=(500, 500), shared=True)
        swipe = tool("swipe", points=(500, 800, 500, 200), shared=True, events=(first,))
        back = tool("back", shared=True, events=(second,))
        finish = tool("finish")
        frames = [30,30,90,90,150,150,30]
        cold = run(self.a, frames, [tap, swipe, back, finish])
        family = scan_family(self.title)
        keys = self.visit.activities["keys"]
        self.assertEqual(self.evidence, dict(complete=True, home=True, error=False, rows=[
            dict(family=family, stage=keys[0], source="model", access="locked"),
            dict(family=family, stage=keys[1], source="model", access="open"),
        ]))
        self.assertNotIn("scan_observations", self.visit.activities)
        self.assertEqual(cold["new_tiers"], 2)
        self.assertEqual((cold["tier_reports"], cold["reported_rows"]), (2, 2))
        self.assertEqual(self.agent.call_count, 4)
        warm = run(self.b, frames, [tool("back", shared=True), finish])
        self.assertEqual(self.evidence["rows"], [
            dict(family=family, stage=key, source="cache", access="unknown") for key in keys
        ])
        self.assertEqual(self.agent.call_count, 2)
        self.assertIn("check unread event categories", self.agent.call_args_list[0].kwargs["goal"])
        self.assertEqual((warm["replayed"], warm["public_hits"]), (2, 2))
        self.assertEqual((warm["cache_moves"], warm["empty_cache_moves"]), (2, 1))
        self.assertEqual((warm["checked_titles"], warm["checked_tiers"]), (1, 2))
        self.assertEqual(warm["nav_replays"], 2)
        self.assertNotIn("locked", str(self.visit.activities["observations"]))
        changed = run(self.b, [30,30,90,90,210,210,30], [
            tool("back", shared=True, events=(self.report(tier("神", 20)).event,)), finish])
        self.assertEqual(self.agent.call_count, 2)
        self.assertEqual(changed["new_tiers"], 1)
        self.assertEqual([row["source"] for row in self.evidence["rows"]], ["cache", "model"])
        data = self.visit.activities
        self.assertEqual([data["events"][k]["level"] for k in data["keys"]], ["初", "神"])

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

    def test_missing_end_time_allows_selection_without_inventing_a_date(self):
        self.agent.side_effect = [self.report(tier("EX", 123)), tool("finish")]
        scan(self.visit)
        self.assertEqual(len(self.visit.activities["keys"]), 1)
        self.assertIsNone(self.visit.activities["rows"][0]["until"])
        self.assertFalse(self.visit.scan_error)

    def test_bad_date_can_be_corrected_without_a_gesture(self):
        log = self.scan_ledger()
        self.agent.side_effect = [self.report(until="tomorrow"), self.report(tier("EX", 101), until=self.until),
                                  tool("finish")]
        scan(self.visit)
        self.assertIn("Invalid end time", self.agent.call_args_list[1].kwargs["goal"])
        self.assertEqual(log.counts["scan_other_calls"], 1)
        self.assertEqual(len(self.visit.activities["keys"]), 1)
        self.assertFalse(self.visit.phone.actions)

    def test_prior_tiers_do_not_mask_entrances_checked_this_visit(self):
        self.track_scan()
        self.visit.runner.screen_log.counts = {}
        data = {}
        record(data, self.report(tier("old", 10), title="A").event)
        record(data, self.report(tier("old", 10), title="B").event)
        self.a.activities = dict(activity_snapshot(data, "12"), exploring=[["A", None, ["old"]], ["B", None, ["old"]]])
        reports = tuple(self.report(title=t).event for t in ("B", "A"))
        self.agent.side_effect = [tool("tap", points=(300, 600), events=reports),
                                  self.report(tier("old", 10), title="A"), tool("finish")]
        scan(self.visit)
        self.assertIn('"pending":["A","B"]', self.agent.call_args_list[1].kwargs["goal"])
        self.assertIn('"pending":["B"]', self.agent.call_args_list[2].kwargs["goal"])
        counts = self.visit.runner.screen_log.counts
        self.assertEqual((counts["checked_titles"], counts["checked_tiers"], counts["listed_pending"]), (1, 1, 1))
        self.assertEqual(scan_family(" Ａ　"), scan_family("A"))
        self.assertEqual([(row["family"], row["stage"]) for row in self.evidence["rows"]], [
            (scan_family("B"), None), (scan_family("A"), None),
            (scan_family("A"), self.visit.activities["keys"][0]),
        ])
        self.assertFalse(self.evidence["complete"])
        self.assertFalse(self.evidence["error"])
        self.assertTrue(self.evidence["home"])

    def test_resuming_preserves_first_star_spelling_and_only_reported_rows(self):
        original = [tier("月 （銀★4）", 48), tier("月 銀★8", 78), tier("月 金★2銀★8", 114), tier("月 金★6銀★4", 138)]
        variants = [tier("月 銀★4", 48), tier("月 (銀★8)", 78), tier("月 (金★2 銀★8)", 114), tier("月 （金★6 銀★4）", 138)]
        data = {}
        record(data, self.report(*original).event)
        before = activity_snapshot(data, "12")
        prior = activity_snapshot(data, "12")
        prior["observations"][0]["levels"].extend(variants + [tier("old", 138)])
        self.a.activities = dict(prior, exploring=[[self.title, None, [x["name"] for x in variants[:3]]]])
        self.visit.runner.screen_log.counts = {}
        self.agent.side_effect = [self.report(), self.report(variants[-1]), self.report(original[-1]), tool("finish")]
        scan(self.visit)
        self.assertEqual(self.visit.activities["keys"], before["keys"])
        self.assertEqual(self.visit.activities["observations"][0]["levels"], original)
        self.assertNotIn("new_tiers", self.visit.runner.screen_log.counts)
        counts = self.visit.runner.screen_log.counts
        self.assertEqual((counts["checked_titles"], counts["checked_tiers"], counts["listed_pending"]), (1, 1, 0))

    def test_star_format_does_not_hide_different_marks_ranks_prices_or_access(self):
        data = {}
        rows = [tier("月 金★2銀★8", 114), tier("月 銀★8金★2", 114), tier("月 赤★2銀★8", 114),
                tier("月 金★2銀★9", 114), tier("月【初】 金★2銀★8", 114), tier("月 金★2 銀★8", 90),
                tier("月 (金★2銀★8)", None), tier("月 （金★2 銀★8）", 114, "locked")]
        record(data, self.report(*rows).event)
        self.assertEqual(list(data[self.title, None].values()), rows)

    @patch("portal.scan_stars.star_rows")
    def test_only_one_isolated_disagreement_on_a_uniquely_aligned_badge_list_is_actionable(self, rows):
        image = screen()
        for names in [("森【初】 銀★4", "森【上】 金★3銀★7"), ("赤 森 銀★4", "青 森 金★3銀★7"),
                      ("森 銀★4", "森 緑★3銀★7"), ("森", "森")]:
            self.assertIsNone(star_conflict(self.report(*(tier(n, 20) for n in names)).event, image))
        rows.assert_not_called()
        report = self.report(tier("森 銀★4", 10), tier("森 金★3銀★7", 20)).event
        for sighting in [[], ["銀★4"], ["銀★4", "銀★4"], ["銀★4", "金★2銀★7"],
                         ["銀★4", "金★3銀★7"], ["銀★8", "金★2銀★8"]]:
            rows.return_value = sighting
            self.assertIsNone(star_conflict(report, image))

    @patch("portal.scan_stars.star_rows", return_value=["銀★4", "金★2銀★8", "金★6銀★4"])
    def test_bad_cached_badges_do_not_count_as_a_read_or_use_the_model_retry(self, rows):
        valid = [tier("森 銀★4", 12), tier("森 金★2銀★8", 20), tier("森 金★6銀★4", 30)]
        wrong = self.report(valid[0], tier("森 金★3銀★7", 20), valid[2]).event
        key = fingerprint(screen(banner=90))
        self.a.activities = dict(build="12", scanCache=dict(pages={key: [wrong]}, visited=[key]))
        self.visit.runner.screen_log.counts = {}
        self.agent.side_effect = [tool("tap", points=(300, 600), events=(wrong,)),
                                  tool("finish", events=(self.report(*valid).event,))]
        scan(self.visit)
        self.assertGreaterEqual(rows.call_count, 3)
        self.assertIn("Recount each color", self.agent.call_args_list[1].kwargs["goal"])
        self.assertEqual(self.visit.runner.screen_log.counts["checked_tiers"], 3)
        self.assertNotIn("金★3", str(self.visit.activities))
        self.assertFalse(self.visit.phone.actions)
        self.assertFalse(self.visit.scan_error)

    @patch("portal.scan_stars.star_rows", return_value=["銀★4", "金★2銀★8"])
    def test_changing_the_reported_count_or_skipping_does_not_hide_an_unresolved_badge(self, rows):
        def read(gold):
            return self.report(tier("森 銀★4", 12), tier(f"森 金★{gold}銀★{10-gold}", 20)).event

        for reply in (tool("finish"), tool("finish", events=(read(4),))):
            self.agent.reset_mock()
            self.agent.side_effect = [tool("finish", events=(read(3),)), reply]
            scan(self.visit)
            self.assertEqual(self.agent.call_count, 2)
            self.assertEqual(self.visit.activities["observations"][0]["levels"], [tier("森 銀★4", 12)])
            self.assertTrue(self.visit.scan_error)

    def test_same_name_different_costs_rechecks_only_conflicting_tiers_before_moving(self):
        self.visit.runner.screen_log.counts = {}
        reports = (self.report(tier("初", 10), tier("月", 20)).event, self.report(tier(" 月 ", 30)).event)
        self.agent.side_effect = [tool("tap", points=(300, 600), events=reports),
                                  self.report(tier("月 ★2", 20), tier("月 ★3", 30)), tool("finish")]
        scan(self.visit)
        self.assertIn("Different STP", self.agent.call_args_list[1].kwargs["goal"])
        self.assertEqual(self.visit.runner.screen_log.counts["tier_conflicts"], 1)
        self.assertEqual(self.visit.activities["observations"][0]["levels"],
                         [tier("初", 10), tier("月 ★2", 20), tier("月 ★3", 30)])
        self.assertFalse(self.visit.phone.actions)
        self.assertFalse(self.visit.scan_error)

    def test_unclear_repeated_labels_never_overwrite_a_valid_row_or_force_more_retries(self):
        self.track_scan()
        report = self.report(tier("初", 10), tier("月", 20), tier("月", 30)).event
        self.agent.side_effect = [tool("finish", events=(report,)), tool("finish", events=(report,))]
        scan(self.visit)
        self.assertEqual(self.agent.call_count, 2)
        self.assertEqual(self.visit.activities["observations"][0]["levels"], [tier("初", 10)])
        self.assertTrue(self.visit.scan_error)
        self.assertFalse(self.visit.activities["scanCache"]["pages"])
        self.assertTrue(self.evidence["error"])
        self.assertFalse(self.evidence["complete"])

    def test_scan_reports_model_cost_without_catalogue_changes(self):
        self.agent.side_effect = [tool("tap", points=(300, 600)), tool("finish")]
        scan(self.visit)
        self.visit.update.assert_any_call()

    def scan_ledger(self):
        log = self.visit.runner.screen_log = ScreenLog(self.job.pk, self.job.execution)
        log.unknown = Mock()
        return log

    def test_return_tap_requires_first_pending_family_and_stable_ack(self):
        first = self.report().event
        second = self.report(title="Z").event
        third = self.report(title="A").event
        for page, fresh, target, expected in ((90, 90, "Z", "same"), (60, 60, "Z", "changed"),
                                              (90, 60, "Z", None), (90, 90, "A", None)):
            with self.subTest(page=page, fresh=fresh, target=target):
                log = self.scan_ledger()
                self.a.activities = {}
                self.visit.sequence = None
                self.visit.phone = Phone(*(screen(banner=i) for i in [90, 90, 150, 150, page, fresh, 30, 210]))
                price = 0 if target == "A" else 3000
                self.agent.side_effect = [
                    tool("tap", points=(300, 500), events=(first, second, third), cost=.001),
                    tool("back", events=(self.report(tier("初", 5)).event,), cost=.002),
                    tool("tap", points=(300, 650), cost=price / 1_000_000),
                    tool("wait", cost=0),
                    tool("finish", events=(self.report(tier("上", 8), title=target).event,), cost=.004),
                ]
                scan(self.visit)
                row = log.snapshot()["0"]
                self.assertEqual(row["scan_new_calls"], 3)
                self.assertEqual(row["scan_new_micro_usd"], 7000)
                self.assertEqual(row["scan_action_micro_usd"], price)
                self.assertEqual(row["scan_candidates"], int(page == fresh))
                self.assertEqual(row["scan_other_calls"], 0)
                for kind in ("same", "changed"):
                    self.assertEqual(row[f"scan_{kind}_calls"], int(expected == kind))
                    self.assertEqual(row[f"scan_{kind}_micro_usd"], 3000 if expected == kind else 0)
                self.assertEqual(len(self.visit.phone.actions), 3)

    def test_intervening_gesture_cancels_pending_return_observation(self):
        log = self.scan_ledger()
        self.visit.phone = Phone(*(screen(banner=i) for i in [90, 90, 150, 150, 90, 90, 45, 45, 210]))
        self.agent.side_effect = [
            tool("tap", points=(300, 500), events=(self.report().event, self.report(title="B").event)),
            tool("back", events=(self.report(tier("初", 5)).event,)),
            tool("tap", points=(300, 650)), tool("back"),
            tool("finish", events=(self.report(tier("上", 8), title="B").event,)),
        ]
        scan(self.visit)
        row = log.snapshot()["0"]
        self.assertEqual(row["scan_action_calls"], 2)
        self.assertEqual(row["scan_candidates"], 1)
        self.assertEqual(row["scan_same_calls"] + row["scan_changed_calls"], 0)

    def test_scan_costs_reconcile_duplicates_failed_calls_and_missing_prices(self):
        log = self.scan_ledger()
        report = self.report(tier("初", 5)).event
        self.agent.side_effect = [tool("record_event", event=report, cost=.001),
                                  VisionError("timeout", called=True),
                                  tool("record_event", event=report), tool("finish", cost=0)]
        scan(self.visit)
        row = log.snapshot()["0"]
        for key in ("calls", "unpriced", "micro_usd"):
            self.assertEqual(sum(row[f"scan_{k}_{key}"] for k in ("new", "repeat", "action", "other")), row[key])
        self.assertEqual(row["scan_repeat_unpriced"], 1)
        self.assertEqual(row["scan_other_unpriced"], 1)
        self.assertEqual(row["scan_action_unpriced"], 0)
        self.assertEqual(row["scan_action_calls"], 1)
        self.assertEqual(row["scan_candidates"], 0)

    def test_same_stalled_gesture_prompts_a_different_route(self):
        self.visit.phone = Phone(*(screen(banner=100) for _ in range(12)))
        tap = tool("tap", points=(300, 600))
        self.agent.side_effect = [tap, tap, tool("back"), tool("finish")]
        scan(self.visit)
        self.assertIn("different route", self.agent.call_args_list[2].kwargs["goal"])
        self.assertNotIn("Already tried here", self.agent.call_args_list[0].kwargs["goal"])
        self.assertIn("Already tried here", self.agent.call_args_list[2].kwargs["goal"])
        self.assertEqual([a["op"] for _, a in self.visit.phone.actions], ["tap", "back"])

    def test_stalled_gesture_preserves_partial_results(self):
        self.visit.phone = Phone(*(screen(banner=100) for _ in range(12)))
        tap = tool("tap", points=(300, 600))
        self.agent.side_effect = [self.report(tier("EX", 24)), tap, tap, tap]
        with self.assertRaises(Unrecognized):
            scan(self.visit)
        self.assertEqual(len(self.visit.phone.actions), 1)
        self.assertEqual(len(self.visit.activities["keys"]), 1)

    def test_unacknowledged_input_does_not_repeat(self):
        log = self.scan_ledger()
        self.visit.phone.act = Mock(return_value=None)
        self.agent.return_value = tool("tap", points=(300, 600))
        with self.assertRaises(UnsafeMenu):
            scan(self.visit)
        self.visit.phone.act.assert_called_once()
        self.assertEqual(log.counts["scan_other_calls"], 1)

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
        self.assertIn("Page already read", self.agent.call_args_list[3].kwargs["goal"])
        self.assertIn("EX", self.agent.call_args_list[3].kwargs["goal"])
        self.assertIn("Event list", self.agent.call_args_list[3].kwargs["hint"])
        self.visit.memory.recommend.assert_not_called()
        self.visit.memory.learn.assert_not_called()
        self.assertEqual(len(self.visit.activities["keys"]), 1)
