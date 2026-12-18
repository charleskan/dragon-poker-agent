import unittest

from baseline import deployed


def run(number, **extra):
    return {**dict(id=number, head_sha=f"{number:040x}", status="completed", conclusion="success",
                   actor={"id": 71898304}, triggering_actor={"id": 71898304}, head_branch="main",
                   path=".github/workflows/drapo-apply.yml", event="push"), **extra}


class Baseline(unittest.TestCase):
    def test_only_successful_main_write_counts(self):
        for job in ("apply", "deploy_app"):
            with self.subTest(job=job):
                def fetch(path):
                    if path.startswith("workflows/"):
                        return {"workflow_runs": [run(7, status="in_progress"), run(6, head_branch="dev"),
                                                  run(5, event="workflow_dispatch"), run(4), run(3)]}
                    number = int(path.split("/")[1])
                    self.assertIn(number, [5, 4, 3])
                    return {"jobs": [dict(name="publish", conclusion="success"),
                                     dict(name=job, head_sha=run(number)["head_sha"],
                                          conclusion="success" if number == 3 else "skipped")]}
                self.assertEqual(deployed(fetch), run(3)["head_sha"])

    def test_clean_plan_only_counts_after_live_verification(self):
        for outcome in ("skipped", "failure", "success"):
            def fetch(path):
                if path.startswith("workflows/"):
                    return {"workflow_runs": [run(1)]}
                return {"jobs": [dict(name="plan", head_sha=run(1)["head_sha"], conclusion="success",
                                      steps=[dict(name="Verify unchanged production", conclusion=outcome)])]}
            self.assertEqual(deployed(fetch), run(1)["head_sha"] if outcome == "success" else "")

    def test_missing_untrusted_or_interrupted_history_forces_reconciliation(self):
        for runs in ([], [run(4, conclusion="failure"), run(3)], [run(3, conclusion="cancelled")],
                     [run(2, actor={"id": 1})], [run(1, event="pull_request")]):
            self.assertEqual(deployed(lambda path: {"workflow_runs": runs}), "")

    def test_mismatched_job_or_invalid_sha_does_not_supply_a_diff(self):
        for head in ("a"*40, "bad\nroute=skip"):
            def fetch(path):
                if path.startswith("workflows/"):
                    return {"workflow_runs": [run(1, head_sha=head)]}
                return {"jobs": [dict(name="apply", conclusion="success", head_sha="bad\nroute=skip")]}
            self.assertEqual(deployed(fetch), "")
