from unittest import TestCase

from scripts.iteration_report import report


def batch(index, cohort="warm", stage="a", version="a", baseline=100, **counts):
    totals = dict(calls=6, micro_usd=60_000, unpriced=0, nav_replays=9, navigation=1, replayed=9,
                  replay_success=9, graph_hits=2, graph_predictions=4, outcome=2, result_replays=1)
    totals.update(counts)
    return dict(version=version*64, cohort=cohort, baseline_seconds_per_round=baseline,
                job=dict(job_id=str(index), id=stage, action="run", active=False, result="success",
                         created=f"2026-12-20T12:{index:02d}:00Z", seconds=300, count=3, done=3,
                         victories=3, usage_total=totals))


class Benchmark(TestCase):
    def test_chronological_streak_requires_independent_validation(self):
        holdout = batch(3, "holdout", "b")
        warm = [batch(1), batch(2)]
        self.assertTrue(report([holdout, *warm])["accepted"])
        for final in (batch(3), batch(3, "holdout"), batch(3, "holdout", "b", version="b"),
                      batch(3, "holdout", "b", unpriced=1), batch(3, "holdout", "b", calls=7),
                      batch(3, "holdout", "b", micro_usd=60_001), batch(3, "holdout", "b", navigation=2),
                      batch(3, "holdout", "b", replay_success=8)):
            self.assertFalse(report([*warm, final])["accepted"])
        self.assertFalse(report([batch(1, "cold"), batch(2), holdout])["accepted"])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            report([*warm, holdout, holdout])

    def test_failed_batch_remains_in_weighted_metrics(self):
        failed = batch(2, calls=3, micro_usd=20_000, nav_replays=1, navigation=1, replayed=1,
                       replay_success=0, graph_hits=0, graph_predictions=1)
        failed["job"].update(result="error", done=1, victories=1)
        result = report([batch(1), failed, batch(3, "holdout", "b")])
        summary = result["groups"][0]
        self.assertEqual(summary["failures"], 1)
        self.assertEqual(summary["calls_per_round"], 9/4)
        self.assertEqual(summary["usd_per_round"], .02)
        self.assertEqual(summary["graph_hit_percent"], 40)
        self.assertAlmostEqual(summary["navigation_replay_percent"], 1000/12)
        self.assertEqual(summary["replay_success_percent"], 90)
        self.assertEqual(result["streak"], 1)
        self.assertFalse(result["accepted"])

    def test_duration_comparison_stays_with_stage_and_earlier_version(self):
        reference = batch(1, version="f", baseline=None)
        slower = batch(2, baseline=None)
        slower["job"]["seconds"] = 331
        rows = report([reference, slower, batch(3, stage="b", baseline=None)])["batches"]
        self.assertEqual(rows[0]["reasons"], ["missing_timing"])
        self.assertEqual(rows[1]["reasons"], ["time_regression"])
        self.assertEqual(rows[2]["reasons"], ["missing_timing"])

    def test_missing_data_and_victory_mismatch_cannot_qualify(self):
        failed = batch(1)
        failed["job"]["victories"] = 4
        missing = batch(2)
        del missing["job"]["usage_total"]
        result = report([failed, missing, batch(3)["job"]])
        self.assertEqual(result["streak"], 0)
        self.assertIsNone(result["groups"][0]["usd_per_round"])
        self.assertIn("incomplete_or_victory_mismatch", result["batches"][0]["reasons"])

    def test_cost_charges_losses_and_flags_earlier_stage_exposure(self):
        failed = batch(2, micro_usd=12000)
        failed["job"].update(result="error", done=1, victories=0)
        result = report([batch(1), failed, batch(3, "holdout", version="b")])
        self.assertEqual(result["groups"][0]["system2_usd_per_win"], .024)
        self.assertIsNone(result["batches"][1]["system2_usd_per_win"])
        self.assertTrue(result["batches"][2]["stage_seen_earlier"])
        missing = batch(2)
        del missing["job"]["victories"]
        for bad in (batch(2, unpriced=1), missing):
            self.assertIsNone(report([batch(1), bad])["groups"][0]["system2_usd_per_win"])
