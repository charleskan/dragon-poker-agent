from types import SimpleNamespace
from unittest import TestCase

import numpy as np

from drapo.openrouter_agent import _recovery_request
from .scan_context import scan_goal


class ScanContextTests(TestCase):
    def test_summary_keeps_last_levels_and_groups_other_titles(self):
        end = "2030-03-02T00:00:00+00:00"
        active, done, old = ("天空", end), ("海", end), ("森", None)
        catalogue = {
            active: {"初": dict(stp=10, access="open"), "EX+": dict(stp=None, access="unknown")},
            done: {f"unrelated{i}": dict(stp=None, access="locked") for i in range(100)},
            old: {},
        }
        goal = scan_goal(catalogue, {active: {"初", "EX+"}, done: set(catalogue[done]), old: set()}, "Try scrolling.", "天空")
        self.assertIn("Try scrolling.", goal)
        self.assertIn('"reported":[{"title":"天空"', goal)
        self.assertIn("including overlaps and rows known from earlier scans", goal)
        self.assertIn("full banner title including category", goal)
        self.assertIn("complete written tier name alone", goal)
        self.assertIn("weekday restrictions", goal)
        self.assertIn("Never compute an end time from a countdown", goal)
        self.assertIn("Only for repeated labels without distinct written ranks", goal)
        self.assertIn("★ and its count in screen order", goal)
        self.assertIn("Prefer Dungeon and adventure menus", goal)
        self.assertNotIn("special dungeon events only", goal.lower())
        self.assertLess(goal.index("special dungeon events first"), goal.index("other visible entrances"))
        self.assertIn("PvE dungeons whose banner or tab clearly shows a limited-time or named event", goal)
        self.assertIn("ordinary permanent stages, practice, PvP, shops, exchanges, rankings and reward collection", goal)
        self.assertIn("Never select a level or depart", goal)
        self.assertNotIn("Explore Special.", goal)
        self.assertNotIn("Skip duplicates", goal)
        self.assertIn('"levels":["初","EX+"]},"海"]', goal)
        self.assertIn('"incomplete":["森"]', goal)
        self.assertNotIn("unrelated", goal)

    def test_prior_names_only_for_unambiguous_current_activity(self):
        key = ("天空", None)
        catalogue = {key: {"旧版【初】": {}, "verified": {}}, ("海", None): {"unrelated": {}}}
        seen = {key: {"verified"}}
        goal = scan_goal(catalogue, seen, "", "天空")
        self.assertIn('["旧版【初】"]', goal)
        self.assertNotIn("unrelated", goal)
        catalogue[("天空", "2030-03-02T00:00:00+00:00")] = {"新版【初】": {}}
        goal = scan_goal(catalogue, seen, "", "天空")
        self.assertNotIn("旧版【初】", goal)
        self.assertNotIn("新版【初】", goal)

    def test_resuming_saved_exploration_is_distinct_from_only_having_a_prior_catalogue(self):
        key = ("天空", None)
        catalogue = {key: {"初": {}}}
        seen = {key: {"初"}}
        initial = scan_goal(catalogue, {}, "", "")
        self.assertIn("from earlier scans. Check current tiers", initial)
        self.assertIn("all visible event dungeon banners, familiar or new", initial)
        self.assertIn("including those with locked or unclear access", initial)
        self.assertIn("in the same response open one clearly accessible entrance", initial)
        self.assertIn("Never select a difficulty or depart", initial)
        self.assertNotIn("instead of restarting", initial)
        resumed = scan_goal(catalogue, seen, "", "")
        self.assertIn("Resume saved exploration", resumed)
        self.assertNotIn("from earlier scans. Check current tiers", resumed)
        self.assertIn("instead of restarting", resumed)
        self.assertIn("unread pages", resumed)
        self.assertIn("possibly cached", resumed)
        self.assertIn("Stop scrolling or cycling when a page repeats", resumed)
        self.assertIn("Skip pages already read this visit", resumed)
        self.assertIn("retrace your route home and call finish on the visible home screen", resumed)

    def test_prior_unseen_labels_are_not_an_instruction_to_keep_reopening_a_list(self):
        a, b = ("天空", None), ("森", None)
        catalogue = {a: {"初": {}, "竜": {}}, b: {"上": {}}}
        seen = {a: {"初"}, b: {"上"}}
        first = scan_goal(catalogue, seen, "", "森")
        self.assertNotIn('"unreviewed":', first)
        self.assertNotIn('"partial":', first)
        self.assertIn('"reported":["天空"', first)
        self.assertIn("No titles listed this visit", first)
        self.assertNotIn("竜", first)
        listed = scan_goal(catalogue, seen, "", "森", {"天空"})
        self.assertIn('"pending":["天空"]', listed)
        self.assertEqual(listed.count("天空"), 1)
        self.assertIn("Old rows may be gone", listed)
        self.assertNotIn("No titles listed this visit", listed)
        self.assertNotIn("in the same response open one", listed)
        self.assertIn("Open a pending entrance only if clearly accessible", listed)
        self.assertIn("If none qualify, skip them and continue exploring or return home to finish", listed)
        self.assertIn("When no accessible unread event entrances or pages remain", listed)
        self.assertLess(listed.index("Prioritize clearly accessible pending entrances"),
                        listed.index("check unread event categories, pages and carousels in screen order"))
        goal = scan_goal(catalogue, {a: {"初"}, b: set()}, "", "", {"天空", "森"})
        self.assertIn('"pending":["天空","森"]', goal)
        goal = scan_goal(catalogue, seen, "", "天空", {"天空", "森"}, {"天空"})
        self.assertIn('"pending":["森"]', goal)
        self.assertIn('"checked":[{"title":"天空"', goal)
        self.assertEqual(goal.count("天空"), 1)
        self.assertIn('"prior_names":["竜"]', goal)
        goal = scan_goal(catalogue, seen, "", "森", {"天空", "森"}, {"天空", "森"})
        self.assertIn("All listed entrances checked this visit", goal)
        self.assertIn("At the end of this list, check for unread event categories, pages or carousels", goal)
        self.assertNotIn("return home if at the end", goal)
        self.assertNotIn('"pending"', goal)
        self.assertEqual(goal.count("森"), 1)

    def test_repeated_titles_keep_distinct_dates(self):
        old = ("天空", "2030-03-02T00:00:00+00:00")
        new = ("天空", "2030-04-02T00:00:00+00:00")
        goal = scan_goal({old: {}, new: {}}, {new: set()}, "", "")
        self.assertIn('"known"', goal)
        self.assertIn(old[1], goal)
        self.assertIn(new[1], goal)

    def test_batch_instructions_only_for_scans(self):
        frame = SimpleNamespace(at=1, first_at=1, duplicates=0, image=np.zeros((1200, 540, 3), np.uint8))
        for phase in ("events", "event_run", "results", "menu"):
            body = _recovery_request([frame], goal="test", last_action=None, hint=None, phase=phase)
            system = body["messages"][0]["content"]
            self.assertEqual("Call exactly one offered tool" in system, phase != "events")
            self.assertEqual("at most one other tool" in system, phase == "events")
            self.assertEqual("record_event" in system, phase == "events")
            self.assertEqual("all readable visible tiers" in system, phase == "events")
            self.assertEqual("levels=[]" in system, phase == "events")
            self.assertEqual("PvE dungeons whose banner or tab clearly shows a limited-time or named event" in system,
                             phase == "events")
            if phase == "events":
                self.assertLess(system.index("special dungeon events first"), system.index("other visible PvE"))
                self.assertIn("Report locked or unclear entrances too. Open only clearly accessible entrances", system)
                self.assertIn("ordinary permanent stages, practice, PvP, shops, exchanges, rankings and reward collection", system)
                self.assertIn("Never select a difficulty, depart, claim rewards or exchange points", system)
                self.assertIn("even if previously known", system)
                self.assertIn("even if locked or already reported", system)
                self.assertIn("Record STP and access for each tier", system)
                self.assertIn("null for unreadable costs and unknown for unclear access", system)
                tool = next(t["function"] for t in body["tools"] if t["function"]["name"] == "record_event")
                self.assertIn("Null for countdowns", tool["parameters"]["properties"]["until"]["description"])
