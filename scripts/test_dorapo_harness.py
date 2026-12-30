from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from scripts import dorapo_harness as harness


class TestCostBound(TestCase):
    def setUp(self):
        self.logs = {}
        self.enterContext(patch.object(harness, "request", side_effect=lambda name, job_id: self.logs[job_id]))

    def job(self, cost, **fields):
        key = uuid4()
        at = len(self.logs) * 2
        usage = dict(micro_usd=cost, calls=int(cost > 0), unpriced=0)
        row = dict(job_id=str(key), active=False, worker_version="one",
                   created=f"2026-01-01T00:00:{at:02d}Z", updated=f"2026-01-01T00:00:{at+1:02d}Z",
                   action="run", id="stage", count=1, done=1, victories=1, result="success",
                   usage={"1": usage}, usage_total=usage)
        self.logs[str(key)] = dict(row, **fields)
        return key

    def test_failed_last_revisit_scores_zero_but_includes_retry_costs(self):
        failed = dict(result="incomplete", done=0, victories=0)
        trials = [[self.job(100)], [self.job(20, victories=0)], [self.job(7, **failed), self.job(3, **failed)]]
        data = harness.dorapo_cost_bound(trials, [])
        self.assertEqual(data["total_micro_usd"], 130)
        self.assertEqual(data["per_revisit_upper_bounds"], [40, 0])
        self.assertEqual(data["score_upper_bound"], 20)
        self.assertAlmostEqual(data["savings_fraction"], .85)

    def test_conflict_keeps_other_revisit_and_all_charges(self):
        defeat = dict(action="defeat", outcome="proposed", model="model", called=True)
        win = dict(action="victory", outcome="proposed", model="local", called=False, reason="memory_hit")
        incident = dict(incident_id=1, phase="results", decisions=[defeat, win])
        trials = [[self.job(100)], [self.job(20, incidents=[incident])], [self.job(30)]]
        data = harness.dorapo_cost_bound(trials, [])
        self.assertEqual(data["outcome_review"][str(trials[1][0])]["reason"], "conflicting_proposals")
        self.assertEqual(data["per_revisit_upper_bounds"], [None, 35])
        self.assertEqual(data["total_micro_usd"], 150)
        self.assertNotIn("score_upper_bound", data)

    def test_zero_baseline_has_only_conditional_bounds(self):
        data = harness.dorapo_cost_bound([[self.job(0)], [self.job(0)], [self.job(1)]], [])
        self.assertEqual(data["per_revisit_upper_bounds"], [50, 0])
        self.assertEqual(data["score_upper_bound"], 25)
        self.assertNotIn("savings_fraction", data)

    def test_unknown_first_result_cannot_establish_reuse(self):
        trials = [[self.job(20, outcome_unknown=True, victories=0)], [self.job(0)], [self.job(0)]]
        data = harness.dorapo_cost_bound(trials, [])
        self.assertEqual(data["unavailable"], "incomplete_trial")
        self.assertNotIn("per_revisit_upper_bounds", data)
        self.assertNotIn("score_upper_bound", data)
        self.assertNotIn("savings_fraction", data)

    def test_invalid_prices_are_not_savings(self):
        for cost in (-1, .5, 0.0, True):
            with self.subTest(cost=cost):
                trials = [[self.job(30)], [self.job(cost)], [self.job(0)]]
                self.assertEqual(harness.dorapo_cost_bound(trials, [])["error"], "unknown_cost")

    def test_shared_setup_is_counted_once_and_negative_savings_are_not_clamped(self):
        scan = self.job(30, action="events")
        data = harness.dorapo_cost_bound([[self.job(30)], [self.job(0)], [self.job(90)]], [scan])
        self.assertEqual(data["total_micro_usd"], 150)
        self.assertEqual(data["per_revisit_upper_bounds"], [37.5, 0])
        self.assertEqual(data["savings_fraction"], -.375)
