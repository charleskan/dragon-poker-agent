"""Offline checks for the scanner's progress summary and action instructions."""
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
        self.assertIn('"reviewed":[{"title":"天空"', goal)
        self.assertIn('"levels":["初","EX+"]},"海"]', goal)
        self.assertIn('"incomplete":["森"]', goal)
        self.assertNotIn("unrelated", goal)

    def test_repeated_titles_keep_distinct_dates(self):
        old = ("天空", "2030-03-02T00:00:00+00:00")
        new = ("天空", "2030-04-02T00:00:00+00:00")
        goal = scan_goal({old: {}, new: {}}, {new: set()}, "", "")
        self.assertIn('"recheck"', goal)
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
