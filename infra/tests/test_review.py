import json
from copy import deepcopy
from io import BytesIO
import shlex
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest

from review import NUMBER, REPO, WEB, WORKER, ORIGIN, latest_worker, review
from state import check_state, STATE

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "drapo-prod-12345"
RELEASE = {"digest": "sha256:" + "a"*64, "openrouter_version": 1, "lookup_version": 7}


def example():
    def resource(address):
        web = address == WEB
        component = "web" if web else "worker"
        env = [dict(name="DRAPO_COMPONENT", value=component), dict(name="DRAPO_ORIGIN", value=ORIGIN)]
        secrets = {"DATABASE_URL": "drapo-database-url", "DRAPO_TRANSFER_LOOKUP_KEY": "drapo-transfer-lookup-key"}
        if web:
            env.append(dict(name="DRAPO_JOB", value="drapo-worker"))
            secrets.update(DJANGO_SECRET_KEY="drapo-django-secret", DRAPO_INITIAL_ADMIN="drapo-initial-admin")
        else:
            secrets.update(CLOUSD_API_KEY="drapo-clousd-api-key", VMOS_CREDENTIALS="drapo-vmos-credentials",
                           OPENROUTER_API_KEY="drapo-openrouter-key")
        for key, name in secrets.items():
            version = "7" if key == "DRAPO_TRANSFER_LOOKUP_KEY" else "1"
            env.append(dict(name=key, value_source=[dict(secret_key_ref=[dict(secret=name, version=version)])]))
        limits = {"cpu": "1", "memory": "1Gi"} if web else {"cpu": "2", "memory": "4Gi"}
        t = dict(service_account=f"drapo-{component}@{PROJECT}.iam.gserviceaccount.com",
                 containers=[dict(image=REPO+"sha256:"+"a"*64, env=env,
                                  resources=[dict(cpu_idle=web, limits=limits)])])
        after = dict(project=PROJECT, name="drapo-"+component, location="asia-northeast1",
                     deletion_protection=True, invoker_iam_disabled=False)
        if web:
            t["scaling"] = [dict(min_instance_count=0, max_instance_count=2)]
            after["template"] = [t]
        else:
            t["max_retries"] = 0
            t["timeout"] = "21600s"
            after["template"] = [dict(task_count=1, parallelism=1, template=[t])]
        return dict(address=address, type="google_cloud_run_v2_service" if web else "google_cloud_run_v2_job",
                    change=dict(actions=["create"], after=after))
    return {"resource_changes": [resource(WEB), resource(WORKER)]}


class AutoApply(unittest.TestCase):
    def test_latest_worker_reports_only_ordered_utc_times(self):
        plan = example()
        row = dict(name="hidden", create_time="2024-02-29T01:02:03.000000002Z",
                   completion_time="2024-02-29T01:02:03.1Z")
        before = plan["resource_changes"][1]["change"]["before"] = dict(latest_created_execution=[row])
        original = deepcopy(plan)
        self.assertIn("建立 2024-02-29T01:02:03.000000002Z 已有結束時間 2024-02-29T01:02:03.100000000Z",
                      latest_worker(plan))
        self.assertNotIn("hidden", latest_worker(plan))
        self.assertEqual(plan, original)
        for rows in (None, [], [row, row], [dict(row, create_time="2023-02-29T01:02:03Z")],
                     [dict(row, completion_time="2024-02-29T01:02:03.000000001Z")],
                     [dict(row, completion_time="2024-02-29T01:02:04Z\nhidden")]):
            before["latest_created_execution"] = rows
            self.assertIn("終止狀態未知", latest_worker(plan))
            self.assertNotIn("hidden", latest_worker(plan))

    def test_worker_update_may_remove_but_not_add_model_configuration(self):
        plan = example()
        web, worker = (r["change"] for r in plan["resource_changes"])
        web["actions"] = ["no-op"]
        worker["actions"] = ["update"]
        worker["before"] = deepcopy(worker["after"])
        legacy = dict(name="LEGACY_MODEL", value="retired")
        worker["before"]["template"][0]["template"][0]["containers"][0]["env"].append(legacy)
        self.assertEqual(review(plan, "one", NUMBER, RELEASE)[1], ["- 更新 共用 Worker"])
        worker["after"]["template"][0]["template"][0]["containers"][0]["env"].append(legacy)
        with self.assertRaises(ValueError):
            review(plan, "one", NUMBER, RELEASE)

    def test_both_components_require_the_same_pinned_lookup_secret(self):
        for version in (None, 0, True, 1, "7"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                review(example(), "one", NUMBER, dict(RELEASE, lookup_version=version))
        plan = example()
        web, job = [r["change"]["after"]["template"][0] for r in plan["resource_changes"]]
        for template in (web, job["template"][0]):
            env = template["containers"][0]["env"]
            key = next(r for r in env if r["name"] == "DRAPO_TRANSFER_LOOKUP_KEY")
            ref = key["value_source"][0]["secret_key_ref"][0]
            for field, bad in (("version", "8"), ("version", "latest"), ("secret", "drapo-vmos-credentials")):
                good, ref[field] = ref[field], bad
                with self.assertRaises(ValueError):
                    review(plan, "one", NUMBER, RELEASE)
                ref[field] = good
            key["value"] = "plaintext"
            with self.assertRaises(ValueError):
                review(plan, "one", NUMBER, RELEASE)
            del key["value"]
            env.remove(key)
            with self.assertRaises(ValueError):
                review(plan, "one", NUMBER, RELEASE)
            env.append(key)

    def test_openrouter_requires_worker_only_pinned_version(self):
        plan = example()
        web, job = [r["change"]["after"]["template"][0] for r in plan["resource_changes"]]
        worker = job["template"][0]["containers"][0]["env"]
        api_key = worker.pop()
        self.assertEqual(api_key["name"], "OPENROUTER_API_KEY")
        with self.assertRaises(ValueError):
            review(plan, "one", NUMBER, RELEASE)
        worker.append(api_key)
        for version in (None, 0, True, 2):
            with self.assertRaises(ValueError):
                review(plan, "one", NUMBER, dict(RELEASE, openrouter_version=version))
        api_key["value"] = "plaintext"
        with self.assertRaises(ValueError):
            review(plan, "one", NUMBER, RELEASE)
        del api_key["value"]
        web["containers"][0]["env"].append(api_key)
        with self.assertRaises(ValueError):
            review(plan, "one", NUMBER, RELEASE)

    def test_reject_stale_image_even_when_both_services_agree(self):
        with self.assertRaises(ValueError):
            review(example(), "one", NUMBER, dict(RELEASE, digest="sha256:" + "b"*64))

    def test_code_binds_actual_changes_and_commit(self):
        plan = example()
        fingerprint = review(plan, "one", NUMBER, RELEASE)[0]
        plan["timestamp"] = "ignored"
        self.assertEqual(fingerprint, review(plan, "one", NUMBER, RELEASE)[0])
        self.assertNotEqual(fingerprint, review(plan, "two", NUMBER, RELEASE)[0])
        with self.assertRaises(ValueError):
            review(plan, "one", "456", RELEASE)
        plan["resource_changes"][0]["change"]["after"]["labels"] = {"revision": "changed"}
        self.assertNotEqual(fingerprint, review(plan, "one", NUMBER, RELEASE)[0])

    def test_reject_replacement_foreign_resources_and_public_data(self):
        for field, value in [("actions", ["delete", "create"]), ("actions", ["delete"]),
                             ("project", "another-project"),
                             ("invoker_iam_disabled", True), ("location", "us-east1")]:
            plan = example()
            change = plan["resource_changes"][0]["change"]
            (change if field == "actions" else change["after"])[field] = value
            with self.assertRaises(ValueError):
                review(plan, "one", NUMBER, RELEASE)
        plan = example()
        plan["resource_changes"][0]["address"] = "google_project_iam_binding.admin"
        with self.assertRaises(ValueError):
            review(plan, "one", NUMBER, RELEASE)

    def test_reject_expanded_cost_and_runtime_settings(self):
        for path, key, value in [
            ((0, "scaling", 0), "max_instance_count", 5),
            ((0, "containers", 0, "resources", 0), "cpu_idle", False),
            ((1, "template", 0), "timeout", "36000s"),
            ((1, "template", 0, "containers", 0, "resources", 0), "limits", {"cpu": "8", "memory": "32Gi"}),
        ]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                plan = example()
                target = plan["resource_changes"][path[0]]["change"]["after"]["template"][0]
                for link in path[1:]:
                    target = target[link]
                target[key] = value
                review(plan, "one", NUMBER, RELEASE)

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

    def test_plan_outputs_and_apply_on_clean_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            for filename in ("ci.sh", "current-main.sh", "review.py", "backend.tf", "versions.tf",
                             ".terraform.lock.hcl"):
                shutil.copy(ROOT / filename, d)
            (d / "runtime").mkdir()
            (d / "state.py").write_text('import os; print(os.environ["TEST_STATE"])')
            (d / "release.py").write_text(f"print({json.dumps(RELEASE)!r})")
            tf = d / "terraform"
            tf.write_text("""#!/bin/bash
if [[ -f backend.tf ]]; then target=gcs; else target=local; fi
echo "$1 $target" >> "$RUNNER_TEMP/calls"
if [[ "$1" == show ]]; then cat "$RUNNER_TEMP/payload"; fi
""")
            tf.chmod(0o700)
            gh = d / "gh"
            gh.write_text("""#!/bin/bash
[[ "$1 $2" == 'api repos/charleskan/dragon-poker-agent/branches/main' ]] || exit 1
echo "$TEST_MAIN"
""")
            gh.chmod(0o700)
            (d / "payload").write_text(json.dumps(example()))
            sha = "a"*40
            env = dict(PATH=directory + ":/usr/bin:/bin", GITHUB_SHA=sha, PROJECT_NUMBER=NUMBER,
                       GITHUB_STEP_SUMMARY=str(d / "summary"), RUNNER_TEMP=directory,
                       TEST_STATE="new", TEST_MAIN=sha, GITHUB_OUTPUT=str(d / "output"))
            def run(mode):
                (d / "calls").write_text("")
                r = subprocess.run(["bash", "ci.sh", mode], cwd=d, env=env, capture_output=True)
                if mode == "plan" and not r.returncode:
                    line = latest_worker(example())
                    self.assertIn(line, r.stdout.decode())
                    self.assertIn(line, (d / "summary").read_text())
                return r.returncode, (d / "calls").read_text().splitlines()
            self.assertEqual(run("plan"), (0, ["init local", "validate local", "plan local", "show local"]))
            def outputs():
                return dict(line.split("=", 1) for line in (d / "output").read_text().splitlines())
            self.assertEqual(outputs(), {"fingerprint": review(example(), sha, NUMBER, RELEASE)[0], "changed": "true"})
            self.assertNotIn(outputs()["fingerprint"], (d / "summary").read_text())
            self.assertNotEqual(run("apply")[0], 0)
            env["EXPECTED_PLAN"] = "0"*64
            code, calls = run("apply")
            self.assertNotEqual(code, 0)
            self.assertNotIn("apply gcs", calls)
            self.assertNotIn("init gcs", calls)
            env["EXPECTED_PLAN"] = outputs()["fingerprint"]
            self.assertEqual(run("apply"), (0, ["init local", "validate local", "plan local", "show local",
                                                 "init gcs", "validate gcs", "plan gcs", "show gcs", "apply gcs"]))
            env["TEST_STATE"] = "existing"
            self.assertEqual(run("plan"), (0, ["init gcs", "validate gcs", "plan gcs", "show gcs"]))
            self.assertEqual(run("apply"), (0, ["init gcs", "validate gcs", "plan gcs", "show gcs", "apply gcs"]))
            env["TEST_MAIN"] = "b"*40
            code, calls = run("apply")
            self.assertNotEqual(code, 0)
            self.assertNotIn("apply gcs", calls)
            env["TEST_MAIN"] = sha
            updated = example()
            updated["resource_changes"][0]["change"]["actions"] = ["update"]
            (d / "payload").write_text(json.dumps(updated))
            code, calls = run("apply")
            self.assertNotEqual(code, 0)
            self.assertNotIn("apply gcs", calls)
            for item in updated["resource_changes"]:
                item["change"]["actions"] = ["no-op"]
            (d / "payload").write_text(json.dumps(updated))
            self.assertEqual(run("plan")[0], 0)
            self.assertEqual(outputs()["changed"], "false")
            env["EXPECTED_PLAN"] = outputs()["fingerprint"]
            code, calls = run("apply")
            self.assertNotEqual(code, 0)
            self.assertNotIn("apply gcs", calls)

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
            enabled, = [line.split("services enable ", 1)[1] for line in actions.splitlines()
                        if "services enable " in line]
            self.assertEqual(set(enabled.split()), {
                "iam.googleapis.com", "iamcredentials.googleapis.com", "sts.googleapis.com",
                "run.googleapis.com", "artifactregistry.googleapis.com", "storage.googleapis.com",
                "secretmanager.googleapis.com",
            })
            worker = f"--member=serviceAccount:drapo-worker@{PROJECT}.iam.gserviceaccount.com"
            worker_grants = [line for line in actions.splitlines() if worker in line]
            self.assertTrue(all("secrets add-iam-policy-binding" in line and
                                "--role=roles/secretmanager.secretAccessor" in line for line in worker_grants))
            self.assertEqual({line.split("add-iam-policy-binding ")[1].split()[0] for line in worker_grants}, {
                "drapo-database-url", "drapo-clousd-api-key", "drapo-vmos-credentials",
                "drapo-openrouter-key", "drapo-transfer-lookup-key",
            })
            for bad in ("roles/owner", "roles/editor", "keys create", "setIamPolicy",
                        "secretmanager.versions.access", "run.jobs.runWithOverrides", "run jobs execute"):
                self.assertNotIn(bad, actions)
            for check in ("assertion.actor_id=='71898304'", "assertion.repository_id=='1497098712'",
                          "assertion.repository_owner_id=='71898304'", "assertion.ref=='refs/heads/main'",
                          "assertion.event_name in ['push','workflow_dispatch']",
                          "assertion.workflow_ref=='charleskan/dragon-poker-agent/.github/workflows/drapo-apply.yml@refs/heads/main'",
                          "/attribute.stage/plan", "/attribute.stage/apply", "/attribute.stage/publish",
                          "environment:drapo-publish')?'publish'", "environment:drapo-apply')?'apply':'plan'",
                          "roles/artifactregistry.writer", "secretmanager.versions.get"):
                self.assertIn(check, actions)
            self.assertNotIn("drapo-plan.yml", actions)
            lookup_grants = [line for line in actions.splitlines()
                             if "secrets add-iam-policy-binding drapo-transfer-lookup-key " in line]
            self.assertEqual(len(lookup_grants), 2)
            for component in ("web", "worker"):
                self.assertTrue(any("roles/secretmanager.secretAccessor" in line and
                                    f"serviceAccount:drapo-{component}@{PROJECT}.iam.gserviceaccount.com" in line
                                    for line in lookup_grants))
            cmd = (ROOT / "update-oidc.sh").read_text().split("\n", 1)[1]
            upgrade = "gcloud iam workload-identity-pools providers update-oidc "
            self.assertTrue(cmd.startswith(upgrade + "github "))
            flags = shlex.split(cmd.replace("\\\n", " "))[6:]
            self.assertEqual(flags[:3], ["--project=drapo-prod-12345", "--location=global",
                                         "--workload-identity-pool=drapo-actions"])
            self.assertEqual(len(flags), 5)
            for flag in flags[3:]:
                self.assertIn(flag, actions)
