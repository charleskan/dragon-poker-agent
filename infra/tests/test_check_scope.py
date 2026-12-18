"""Exercise the offline check plan without GitHub or cloud credentials."""
import subprocess
import unittest
from unittest.mock import patch

from check_scope import changed_paths, classify, expected_results


FULL = {"test", "app", "postgres", "browser"}
BASE = "a" * 40


class Scope(unittest.TestCase):
    def test_targeted_changes(self):
        for paths, route, checks in [
            (["drapo/jev.py", "drapo/stream.py"], "app", {"app"}),
            (["portal/static/app.js", "portal/static/style.css", "desktop/scenes.js"], "app", {"browser"}),
            (["portal/static/index.html", "portal/static/hero-hd.webp"], "app", {"browser"}),
            (["portal/cloud.py"], "app", {"app", "postgres", "browser"}),
            (["tests/test_core.py", "scripts/test_cloud.py"], "skip", {"app"}),
            (["portal/tests.py", "portal/test_api.py", "portal/qa_settings.py"], "skip",
             {"app", "postgres", "browser"}),
            (["scripts/check_web.py", "scripts/check_web.cjs"], "skip", {"browser"}),
            (["README.md", "WEB-CHECKS.md", "docs/event-ui.png"], "skip", set()),
        ]:
            with self.subTest(paths=paths):
                self.assertEqual(classify(paths), (route, checks))

    def test_mixed_and_shared_runtime_inputs_keep_full_coverage(self):
        for path in ("portal/migrations/0019_new.py", "requirements.txt", "requirements-cloud.txt",
                     "requirements-stream.txt", "requirements-web.txt", "scripts/farm.py",
                     "manage.py", "model/pve.npz", "Dockerfile.cloud", "Dockerfile.cloud.dockerignore"):
            with self.subTest(path=path):
                self.assertEqual(classify([path]), ("app", FULL))
        self.assertEqual(classify(["drapo/jev.py", "portal/static/app.js"]), ("app", FULL))
        self.assertEqual(classify(["portal/cloud.py", "portal/test_cloud.py", "WEB.md"]), ("app", FULL))
        self.assertEqual(classify(["tests/test_core.py", "README.md"]), ("skip", FULL))

    def test_infra_ci_or_unknown_path_overrides_shortcuts(self):
        for path in ("infra/README.md", "infra/tests/test_review.py", "infra/main.tf",
                     ".github/workflows/drapo-checks.yml", "Dockerfile.local",
                     "requirements-new.txt", "scripts/cloud_deploy.py", "model/unknown.npz", "tests/run.sh",
                     "drapo/nested/code.py", "portal/static/../app.js", "docs/setup.py",
                     "README.md\nroute=skip", "drapo/$(echo hi).py", "portal/static/unlisted.webp"):
            with self.subTest(path=path):
                self.assertEqual(classify(["README.md", path, "drapo/jev.py"]), ("infra", FULL))

    def test_gate_expects_every_job_including_image(self):
        self.assertEqual(expected_results(*classify(["drapo/jev.py"])), {
            "scope": "success", "image": "success", "app": "success",
            "test": "skipped", "postgres": "skipped", "browser": "skipped",
        })
        for paths in (["README.md"], ["tests/test_core.py"], ["portal/test_api.py", "WEB.md"]):
            self.assertEqual(expected_results(*classify(paths))["image"], "skipped")
        self.assertEqual(expected_results(*classify([])), {job: "success" for job in FULL | {"scope", "image"}})

    @patch("subprocess.run")
    def test_manual_or_invalid_base_never_reaches_git(self, run):
        for event, base in (("workflow_dispatch", BASE), ("push", ""), ("push", "--all"),
                            ("push", BASE + "\n"), ("pull_request", "HEAD~1")):
            self.assertEqual(classify(changed_paths(event, base)), ("infra", FULL))
        run.assert_not_called()

    @patch("subprocess.check_output")
    @patch("subprocess.run")
    def test_invalid_history_and_empty_diff_force_full_checks(self, run, diff):
        for code in (1, 128):  # Not an ancestor, or missing object.
            run.side_effect = subprocess.CalledProcessError(code, "git")
            self.assertEqual(classify(changed_paths("push", BASE)), ("infra", FULL))
        diff.assert_not_called()
        run.side_effect = None
        diff.return_value = b""
        self.assertEqual(classify(changed_paths("push", BASE)), ("infra", FULL))
        diff.side_effect = subprocess.CalledProcessError(128, "git")
        self.assertEqual(classify(changed_paths("pull_request", BASE)), ("infra", FULL))

    @patch("subprocess.check_output")
    @patch("subprocess.run")
    def test_compare_checkout_including_deletions_and_literal_newlines(self, run, diff):
        diff.return_value = b"infra/main.tf\0README.md\0drapo/foo\nroute=skip.py\0"
        paths = changed_paths("pull_request", BASE)
        self.assertEqual(run.call_args.args[0], ["git", "merge-base", "--is-ancestor", BASE, "HEAD"])
        self.assertTrue(run.call_args.kwargs["check"])
        args = diff.call_args.args[0]
        self.assertIn("--no-renames", args)
        self.assertIn("-z", args)
        self.assertEqual(args[-3:], [BASE, "HEAD", "--"])
        self.assertEqual(paths, ["infra/main.tf", "README.md", "drapo/foo\nroute=skip.py"])
        self.assertEqual(classify(paths), ("infra", FULL))
