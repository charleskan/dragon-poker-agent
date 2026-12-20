from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
import json

from scripts.iterate import run
from scripts.test_iteration_report import batch


class Iterate(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / "trial.json"
        self.plan = [dict(stage=s, cohort=c, baseline_seconds_per_round=100)
                     for s, c in (("a", "warm"), ("a", "warm"), ("b", "holdout"))]

    def job(self, i, **counts):
        return dict(batch(i, stage=self.plan[i-1]["stage"], **counts)["job"],
                    worker_version="a"*64, incidents=["not stored"])

    def test_resume_same_nonce_and_poll_without_relaunch(self):
        call = Mock(side_effect=[TimeoutError, dict(job_id="1"), TimeoutError, dict(self.job(1), active=True),
                                 self.job(1, calls=8)])
        for _ in range(2):
            with self.assertRaises(TimeoutError):
                run(self.plan, self.path, call)
        pause = Mock()
        result = run(self.plan, self.path, call, pause)
        self.assertEqual(call.call_args_list[0], call.call_args_list[1])
        self.assertEqual(call.call_count, 5)
        pause.assert_called_once()
        self.assertEqual(result["batches"][0]["reasons"], ["calls_per_round"])
        self.assertNotIn("incidents", self.path.read_text())
        self.assertFalse(run(self.plan, self.path, call)["accepted"])
        with self.assertRaises(ValueError):
            run(self.plan[:1], self.path, call)

    def test_accept_only_after_independent_holdout(self):
        calls = Mock(side_effect=[j for n in range(1, 4) for j in (dict(job_id=str(n)), self.job(n))])
        self.assertTrue(run(self.plan, self.path, calls)["accepted"])
        self.assertEqual(len(json.loads(self.path.read_text())["records"]), 3)
        self.assertTrue(run(self.plan, self.path, calls)["accepted"])
        self.assertEqual(calls.call_count, 6)

    def test_reject_overlap_before_start(self):
        self.plan[-1]["stage"] = "a"
        call = Mock()
        with self.assertRaises(ValueError):
            run(self.plan, self.path, call)
        call.assert_not_called()
