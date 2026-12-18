"""Exercise the app-only CLI offline, including release metadata and v2 wire formats."""
from copy import deepcopy
from io import BytesIO, StringIO
import json
import os
import subprocess
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import deploy_app as app
from deploy_app import API, NUMBER, ORIGIN, PARENT, PROJECT, REPO, WEB, WORKER

BASE, SHA = "a" * 40, "b" * 40
OLD, NEW = REPO + "sha256:" + "1" * 64, REPO + "sha256:" + "2" * 64
VERSIONS = {"drapo-database-url": "4", "drapo-django-secret": "5", "drapo-initial-admin": "6",
            "drapo-transfer-lookup-key": "7", "drapo-clousd-api-key": "8",
            "drapo-vmos-credentials": "9", "drapo-openrouter-key": "10"}


def fixture(name):
    web = name == WEB
    component = "web" if web else "worker"
    env = [dict(name="DRAPO_COMPONENT", value=component), dict(name="DRAPO_ORIGIN", value=ORIGIN)]
    secrets = {"DATABASE_URL": "drapo-database-url", "DRAPO_TRANSFER_LOOKUP_KEY": "drapo-transfer-lookup-key"}
    if web:
        env.append(dict(name="DRAPO_JOB", value="drapo-worker"))
        secrets.update(DJANGO_SECRET_KEY="drapo-django-secret", DRAPO_INITIAL_ADMIN="drapo-initial-admin")
    else:
        secrets.update(CLOUSD_API_KEY="drapo-clousd-api-key", VMOS_CREDENTIALS="drapo-vmos-credentials",
                       OPENROUTER_API_KEY="drapo-openrouter-key")
    for key, secret in secrets.items():
        env.append(dict(name=key, valueSource=dict(secretKeyRef=dict(secret=secret, version=VERSIONS[secret]))))
    container = dict(name="app-1", image=OLD, env=env)
    template = dict(containers=[container], serviceAccount=f"drapo-{component}@{PROJECT}.iam.gserviceaccount.com")
    data = dict(name=name, etag=f'"{component}-1"', generation="1", observedGeneration="1",
                terminalCondition=dict(type="Ready", state="CONDITION_SUCCEEDED"), uid=component,
                labels={"managed": "terraform"}, annotations={"example.org/key": "keep"}, launchStage="GA")
    if web:
        container.update(resources=dict(limits=dict(cpu="1000m", memory="1Gi"), cpuIdle=True, startupCpuBoost=True),
                         ports=[dict(name="http1", containerPort=8080)],
                         startupProbe=dict(timeoutSeconds=240, periodSeconds=240, failureThreshold=1,
                                           tcpSocket=dict(port=8080)))
        template.update(scaling=dict(maxInstanceCount=2), timeout="300s", maxInstanceRequestConcurrency=32)
        rev = "drapo-web-00001-xyz"
        traffic = dict(type="TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", percent=100)
        data.update(template=template, traffic=[traffic], trafficStatuses=[dict(traffic, revision=rev)],
                    latestReadyRevision=WEB + "/revisions/" + rev, latestCreatedRevision=WEB + "/revisions/" + rev,
                    scaling=dict(scalingMode="AUTOMATIC"), ingress="INGRESS_TRAFFIC_ALL")
    else:
        container["resources"] = dict(limits=dict(cpu="2", memory="4Gi"))
        template.update(executionEnvironment="EXECUTION_ENVIRONMENT_GEN2", maxRetries=0, timeout="21600s")
        data.update(template=dict(taskCount=1, parallelism=1, template=template, labels={"job": "keep"}),
                    latestCreatedExecution=dict(name="old"), executionCount=3, client="terraform")
    return data


def container(data):
    t = data["template"]
    return t.get("template", t)["containers"][0]


class Deployment(unittest.TestCase):
    def setUp(self):
        self.live = {name: fixture(name) for name in (WORKER, WEB)}
        self.events = []
        self.writes = []
        self.failure = None
        self.output = StringIO()
        for mock in (patch.dict(os.environ, dict(PATH="/usr/bin", PREVIOUS_SHA=BASE, GITHUB_SHA=SHA,
                                                STATE_TOKEN="google-token", GH_TOKEN="gh-token",
                                                PROJECT_NUMBER=NUMBER), clear=True),
                     patch("sys.argv", ["deploy_app.py"]), patch("sys.stdout", self.output),
                     patch("subprocess.run", self.current_main), patch("time.sleep"),
                     patch("urllib.request.OpenerDirector.open", side_effect=self.request)):
            mock.start()
            self.addCleanup(mock.stop)

    def current_main(self, args, check, timeout, env):
        self.assertTrue(check and args[0] == "bash" and args[1].endswith("/current-main.sh"))
        self.assertEqual(env["GITHUB_SHA"], SHA)
        self.assertEqual(env["GH_TOKEN"], "gh-token")
        self.assertNotIn("STATE_TOKEN", env)
        self.events.append("main")
        if self.failure == "superseded" and self.writes:
            raise subprocess.CalledProcessError(1, args)

    def request(self, req, timeout):
        self.assertGreater(timeout, 0)
        self.assertEqual(req.get_header("Authorization"), "Bearer google-token")
        url = req.full_url
        if req.get_method() == "PATCH":
            self.assertEqual(req.get_header("Content-type"), "application/json")
            name = url.removeprefix(API).split("?")[0]
            self.assertEqual(url, API + name + ("?updateMask=template.containers" if name == WEB else ""))
            self.assertEqual(self.events[-1], "main")
            self.events.append("patch " + name)
            body = json.loads(req.data)
            self.writes.append(body)
            self.assertEqual(body["etag"], self.live[name]["etag"])
            if self.failure == "conflict":
                raise HTTPError(url, 409, "private error text", {}, None)
            self.operation = PARENT.replace(PROJECT, NUMBER) + "/operations/update-" + str(len(self.writes))
            data = {"name": self.operation}
        else:
            self.assertEqual(req.get_method(), "GET")
            data = self.read(url)
        return BytesIO(json.dumps(data).encode())

    def read(self, url):
        if url.startswith("https://artifactregistry.googleapis.com/v1/"):
            name = url.split("/v1/")[1]
            digest = {BASE: OLD, SHA: NEW}[name.split("/")[-1]].removeprefix(REPO)
            return dict(name=name, version=name.split("/tags/")[0] + "/versions/" + digest)
        if url.startswith("https://secretmanager.googleapis.com/v1/"):
            path, latest = url.split("/v1/")[1].rsplit("/", 1)
            self.assertEqual(latest, "latest")
            return dict(name=path + "/" + VERSIONS[path.split("/")[-2]], state="ENABLED")
        if url in (API + WORKER, API + WEB):
            name = url.removeprefix(API)
            self.events.append("get " + name)
            return self.live[name]
        self.assertEqual(url, API + self.operation)
        name = self.writes[-1]["name"]
        self.events.append("poll " + name)
        result = dict(name=self.operation, done=True)
        if self.failure == name:
            return dict(result, error=dict(message="private error text"))
        if self.failure != "stale":
            container(self.live[name])["image"] = NEW
            self.live[name].update(generation="2", observedGeneration="2", etag='"updated"')
        if self.failure == "pending":
            self.live[name]["reconciling"] = True
        if self.failure == "concurrent" and name == WEB:
            container(self.live[WORKER])["image"] = OLD
        return dict(result, response=self.live[name])

    def fails(self):
        with self.assertRaises(SystemExit) as exit:
            app.main()
        self.assertEqual(exit.exception.code, 1)
        self.assertIn("Terraform", self.output.getvalue())
        for private in ("google-token", "gh-token", "private error text"):
            self.assertNotIn(private, self.output.getvalue())

    def test_preserves_job_and_complete_web_container_and_waits_in_order(self):
        expected = deepcopy(self.live)
        for data in expected.values():
            container(data)["image"] = NEW
        job = expected[WORKER]
        for field in ("uid", "generation", "observedGeneration", "terminalCondition",
                      "executionCount", "latestCreatedExecution"):
            del job[field]
        web = dict(name=WEB, etag=expected[WEB]["etag"], template=dict(containers=[container(expected[WEB])]))
        app.main()
        self.assertEqual(self.writes, [job, web])
        self.assertEqual(self.events[:8], ["get " + WORKER, "get " + WEB,
                         "main", "patch " + WORKER, "poll " + WORKER, "get " + WORKER, "main", "patch " + WEB])
        self.assertIn("poll " + WEB, self.events)
        self.assertIn("get " + WEB, self.events[self.events.index("poll " + WEB):])
        app.main()
        self.assertEqual(len(self.writes), 2)

    def test_refuses_drift_before_either_write(self):
        job, web = self.live[WORKER], self.live[WEB]
        task = job["template"]["template"]
        t = web["template"]
        for obj, key, value in [
            (job, "name", WEB), (job, "runExecutionToken", "run"), (job, "startExecutionToken", "run"),
            (job, "unknownInput", True), (job, "reconciling", True), (web, "observedGeneration", "2"),
            (web["terminalCondition"], "state", "CONDITION_FAILED"), (web, "etag", ""),
            (web, "invokerIamDisabled", True), (web, "traffic", [dict(app.LATEST, tag="old")]),
            (web, "traffic", [dict(app.LATEST, percent=50)]), (web, "latestReadyRevision", "other"),
            (web["trafficStatuses"][0], "revision", "other"), (web["scaling"], "minInstanceCount", 1),
            (web["scaling"], "scalingMode", "MANUAL"), (t, "timeout", "3600s"),
            (t["scaling"], "maxInstanceCount", 3), (t, "maxInstanceRequestConcurrency", 80),
            (t, "containers", t["containers"] * 2), (t, "serviceAccount", "another"),
            (job["template"], "taskCount", 2), (job["template"], "parallelism", 2),
            (task, "maxRetries", 3), (task, "timeout", "3600s"), (task, "volumes", [{}]),
            (container(job), "image", REPO + "sha256:" + "c"*64), (container(web), "image", OLD + ":tag"),
            (container(web), "image", OLD.replace(PROJECT, "another")), (container(job), "command", ["sh"]),
            (container(web), "volumeMounts", [{}]), (container(job), "args", ["run"]),
            (container(web)["resources"], "cpuIdle", False), (container(job)["resources"]["limits"], "cpu", "1"),
            (container(web), "env", container(web)["env"] * 2), (container(job)["env"][0], "value", "web"),
        ]:
            with self.subTest(key=key), patch.dict(obj, {key: value}):
                self.fails()
                self.assertFalse(self.writes)
        del task["maxRetries"]
        self.fails()
        self.assertFalse(self.writes)

    def test_every_secret_must_match_the_enabled_latest_numeric_version(self):
        for resource in self.live.values():
            for env in container(resource)["env"]:
                if "valueSource" in env:
                    ref = env["valueSource"]["secretKeyRef"]
                    for field, value in (("version", "1"), ("version", "latest"), ("secret", "another")):
                        with self.subTest(key=env["name"], field=field), patch.dict(ref, {field: value}):
                            self.fails()
                    with patch.dict(env, value="private error text"):
                        self.fails()
        self.assertFalse(self.writes)

    def test_bad_inputs_block_all_writes(self):
        for key in ("PROJECT_NUMBER", "STATE_TOKEN", "GH_TOKEN", "GITHUB_SHA", "PREVIOUS_SHA"):
            with self.subTest(key=key), patch.dict(os.environ, {key: ""}):
                self.fails()
        self.assertFalse(self.writes)

    def test_failed_or_unconfirmed_worker_never_updates_web(self):
        for failure in ("conflict", WORKER, "pending", "stale", "superseded"):
            with self.subTest(failure=failure):
                self.live[WORKER] = fixture(WORKER)
                self.writes.clear()
                self.failure = failure
                self.fails()
                self.assertEqual([r["name"] for r in self.writes], [WORKER])

    def test_failed_web_retries_only_web(self):
        self.failure = WEB
        self.fails()
        self.assertIn("drapo-worker 已更新", self.output.getvalue())
        self.failure = None
        app.main()
        self.assertEqual([r["name"] for r in self.writes], [WORKER, WEB, WEB])

    def test_worker_timeout_and_late_drift_fail_closed(self):
        with patch("time.monotonic", side_effect=[0, 361]):
            self.fails()
        self.assertEqual([r["name"] for r in self.writes], [WORKER])
        self.failure = "concurrent"
        self.fails()
        self.assertIn("drapo-worker image", self.output.getvalue())

    def prepare_verify(self):
        del os.environ["PREVIOUS_SHA"], os.environ["GH_TOKEN"]
        for data in self.live.values():
            container(data)["image"] = NEW
        args = patch("sys.argv", ["deploy_app.py", "verify"])
        args.start()
        self.addCleanup(args.stop)

    def test_verify_get_only_reports_safe_metadata_with_ready_job_condition(self):
        self.prepare_verify()
        job = self.live[WORKER]
        job["conditions"] = [job.pop("terminalCondition")]
        self.live[WEB]["invokerIamDisabled"] = False
        del self.live[WEB]["traffic"]
        app.main()
        self.assertEqual(self.events, ["get " + WORKER, "get " + WEB])
        self.assertFalse(self.writes)
        for field in (WORKER + " generation=1", WEB + " generation=1", "latestReadyRevision=drapo-web-00001-xyz",
                      NEW.removeprefix(REPO)):
            self.assertIn(field, self.output.getvalue())

    def test_service_ceiling_does_not_replace_the_revision_cap(self):
        self.prepare_verify()
        web = self.live[WEB]
        for maximum in (1, 2, 20, 100):
            with self.subTest(maximum=maximum), patch.dict(web["scaling"], maxInstanceCount=maximum):
                app.main()
                self.assertIn(f"serviceMax={maximum} revisionMax=2", self.output.getvalue())
                with patch.dict(web["template"]["scaling"], maxInstanceCount=3):
                    self.fails()
        self.assertFalse(self.writes)

    def test_verify_requires_exact_target_and_reports_only_safe_field_names(self):
        self.prepare_verify()
        job, web = self.live[WORKER], self.live[WEB]
        for obj, key, value, field in (
            (container(job), "image", OLD, "image"), (container(web), "image", OLD, "image"),
            (web, "invokerIamDisabled", True, "invokerIamDisabled"),
            (job["template"]["template"], "vpcAccess", {"connector": "private error text"}, "vpcAccess"),
            (container(web), "command", ["private error text"], "command"),
            (container(job)["env"][2], "value", "private error text", "DATABASE_URL"),
        ):
            with self.subTest(field=field), patch.dict(obj, {key: value}):
                self.output.truncate(0)
                self.output.seek(0)
                self.fails()
                self.assertIn(field, self.output.getvalue())
        del web["template"]["scaling"]
        self.fails()
        self.assertIn("scaling", self.output.getvalue())
        self.assertFalse(self.writes)

    def test_verify_refuses_ambiguous_or_failed_job_readiness(self):
        self.prepare_verify()
        job = self.live[WORKER]
        success = job.pop("terminalCondition")
        failed = dict(type="Ready", state="CONDITION_FAILED", message="private error text")
        for conditions in ([], [failed], [success, success], [dict(success, type="Other")]):
            job["conditions"] = conditions
            self.fails()
        job.update(terminalCondition=failed, conditions=[success])
        self.fails()
        self.assertFalse(self.writes)
