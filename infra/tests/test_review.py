"""Exercise deployment approval and the owner setup script without Google credentials."""
import json
from io import BytesIO
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest

from review import NUMBER, REPO, WEB, WORKER, ORIGIN, review
from state import check_state, STATE

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "drapo-prod-12345"


def example():
    def resource(address):
        web = address == WEB
        component = "web" if web else "worker"
        env = [dict(name="DRAPO_COMPONENT", value=component), dict(name="DRAPO_ORIGIN", value=ORIGIN)]
        secrets = {"DATABASE_URL": "drapo-database-url"}
        if web:
            env.append(dict(name="DRAPO_JOB", value="drapo-worker"))
            secrets.update(DJANGO_SECRET_KEY="drapo-django-secret", DRAPO_INITIAL_ADMIN="drapo-initial-admin")
        else:
            env.append(dict(name="DRAPO_VISION_MODEL", value="gemini-3.1-flash-lite"))
            secrets.update(CLOUSD_API_KEY="drapo-clousd-api-key")
        for key, name in secrets.items():
            env.append(dict(name=key, value_source=[dict(secret_key_ref=[dict(secret=name, version="1")])]))
        t = dict(service_account=f"drapo-{component}@{PROJECT}.iam.gserviceaccount.com",
                 containers=[dict(image=REPO+"sha256:"+"a"*64, env=env)])
        after = dict(project=PROJECT, name="drapo-"+component, location="asia-northeast1",
                     deletion_protection=True, invoker_iam_disabled=False)
        if web:
            t["scaling"] = [dict(min_instance_count=0)]
            after["template"] = [t]
        else:
            t["max_retries"] = 0
            after["template"] = [dict(task_count=1, parallelism=1, template=[t])]
        return dict(address=address, type="google_cloud_run_v2_service" if web else "google_cloud_run_v2_job",
                    change=dict(actions=["create"], after=after))
    return {"resource_changes": [resource(WEB), resource(WORKER)]}


class Approval(unittest.TestCase):
    def test_code_binds_actual_changes_and_commit(self):
        plan = example()
        fingerprint = review(plan, "one", NUMBER)[0]
        plan["timestamp"] = "ignored"
        self.assertEqual(fingerprint, review(plan, "one", NUMBER)[0])
        self.assertNotEqual(fingerprint, review(plan, "two", NUMBER)[0])
        with self.assertRaises(ValueError):
            review(plan, "one", "456")
        plan["resource_changes"][0]["change"]["after"]["labels"] = {"revision": "changed"}
        self.assertNotEqual(fingerprint, review(plan, "one", NUMBER)[0])

    def test_reject_replacement_foreign_resources_and_public_data(self):
        for field, value in [("actions", ["delete", "create"]), ("actions", ["delete"]),
                             ("project", "another-project"),
                             ("invoker_iam_disabled", True), ("location", "us-east1")]:
            plan = example()
            change = plan["resource_changes"][0]["change"]
            (change if field == "actions" else change["after"])[field] = value
            with self.assertRaises(ValueError):
                review(plan, "one", NUMBER)
        plan = example()
        plan["resource_changes"][0]["address"] = "google_project_iam_binding.admin"
        with self.assertRaises(ValueError):
            review(plan, "one", NUMBER)

    def test_state_lookup(self):
        def responses(*pages):
            replies = iter(pages)
            def fetch(request, timeout):
                return BytesIO(json.dumps({"kind": "storage#objects", "items": next(replies)}).encode())
            return fetch
        self.assertEqual(check_state("test", responses([], [])), "new")
        self.assertEqual(check_state("test", responses([{"name": STATE}])), "existing")
        with self.assertRaises(ValueError):
            check_state("test", responses([], [{"name": STATE}]))
        with self.assertRaises(ValueError):
            check_state("test", responses([{"name": "prod/default.tflock"}]))
        with self.assertRaises(ValueError):
            check_state("test", lambda *args, **kwargs: BytesIO(b"{}"))
        def denied(*args, **kwargs):
            raise PermissionError()
        with self.assertRaises(PermissionError):
            check_state("test", denied)

    def test_preview_and_approval_on_clean_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            for filename in ("ci.sh", "review.py", "backend.tf", "versions.tf",
                             ".terraform.lock.hcl"):
                shutil.copy(ROOT / filename, d)
            (d / "runtime").mkdir()
            (d / "state.py").write_text('import os; print(os.environ["TEST_STATE"])')
            (d / "release.py").write_text("print('{}')")
            tf = d / "terraform"
            tf.write_text("""#!/bin/bash
if [[ -f backend.tf ]]; then target=gcs; else target=local; fi
echo "$1 $target" >> "$RUNNER_TEMP/calls"
if [[ "$1" == show ]]; then cat "$RUNNER_TEMP/payload"; fi
""")
            tf.chmod(0o700)
            (d / "payload").write_text(json.dumps(example()))
            env = dict(PATH=directory + ":/usr/bin:/bin", GITHUB_SHA="one", PROJECT_NUMBER=NUMBER,
                       GITHUB_STEP_SUMMARY=str(d / "summary"), RUNNER_TEMP=directory,
                       TEST_STATE="new", APPROVAL="0"*64)
            def run(mode):
                (d / "calls").write_text("")
                r = subprocess.run(["bash", "ci.sh", mode], cwd=d, env=env, capture_output=True)
                return r.returncode, (d / "calls").read_text().splitlines()
            self.assertEqual(run("plan"), (0, ["init local", "validate local", "plan local", "show local"]))
            code, calls = run("apply")
            self.assertNotEqual(code, 0)
            self.assertNotIn("apply gcs", calls)
            self.assertNotIn("init gcs", calls)
            env["APPROVAL"] = review(example(), "one", NUMBER)[0]
            self.assertEqual(run("apply"), (0, ["init local", "validate local", "plan local", "show local",
                                                 "init gcs", "validate gcs", "plan gcs", "show gcs", "apply gcs"]))
            env["TEST_STATE"] = "existing"
            self.assertEqual(run("plan"), (0, ["init gcs", "validate gcs", "plan gcs", "show gcs"]))

    def test_bootstrap_limits_the_github_identities(self):
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            stub = d / "terraform"
            stub.write_text("#!/bin/bash\necho terraform >> \"$TMPDIR/ops\"\nexit 1\n")
            stub.chmod(0o700)
            cloud = d / "gcloud"
            cloud.write_text("""#!/bin/bash
echo "$*" >> "$TMPDIR/ops"
[[ "$1" == --project=drapo-prod-12345 ]] || exit 99
case "$*" in
  *"billing projects describe"*) echo True ;;
  *"artifacts repositories describe "*immutableTags*) echo True ;;
  *"artifacts repositories describe "*) echo DOCKER ;;
  *"projects describe"*|*"buckets describe"*) echo 481892049079 ;;
  *"iam "*" describe "*|*"storage objects describe"*) exit 1 ;;
esac
""")
            cloud.chmod(0o700)
            env = dict(PATH=directory + ":/usr/bin:/bin", TMPDIR=directory, LC_ALL="en_US.UTF-8")
            args = ["bash", "bootstrap.sh", "setup"]
            self.assertNotEqual(subprocess.run(args, input="wrong\n", text=True, cwd=ROOT, env=env,
                                               capture_output=True).returncode, 0)
            self.assertNotIn("services enable", (d / "ops").read_text())
            result = subprocess.run(args, input=PROJECT+"\n", text=True, cwd=ROOT, env=env, check=True, capture_output=True)
            self.assertIn(f"{PROJECT}（{NUMBER}），步驟 setup", result.stdout)
            self.assertIn("projects/481892049079/locations/global/workloadIdentityPools/drapo-actions/providers/github", result.stdout)
            self.assertIn("GCP_WIF_PROVIDER", result.stdout)
            actions = (d / "ops").read_text()
            self.assertNotIn("terraform", actions.splitlines())
            self.assertNotIn("storage objects describe", actions)
            for bad in ("roles/owner", "roles/editor", "keys create", "setIamPolicy",
                        "secretmanager.versions.access", "run.jobs.runWithOverrides", "run jobs execute"):
                self.assertNotIn(bad, actions)
            for check in ("assertion.actor_id=='71898304'", "assertion.repository_id=='1497098712'",
                          "assertion.event_name=='workflow_dispatch'", "drapo-apply.yml@refs/heads/main",
                          "/attribute.stage/plan", "/attribute.stage/apply", "/attribute.stage/publish",
                          "environment:drapo-publish", "roles/artifactregistry.writer", "secretmanager.versions.get"):
                self.assertIn(check, actions)
