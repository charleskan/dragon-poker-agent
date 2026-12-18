"""Deploy the existing production Job then Service, or verify the release read-only."""
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener

import release
from review import NUMBER, ORIGIN, PROJECT, REGION, REPO

API = "https://run.googleapis.com/v2/"
PARENT = f"projects/{PROJECT}/locations/{REGION}"
WORKER = PARENT + "/jobs/drapo-worker"
WEB = PARENT + "/services/drapo-web"
LATEST = {"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}
METADATA = {"labels", "annotations", "client", "clientVersion"}
JOB_FIELDS = METADATA | {"name", "etag", "template", "launchStage", "binaryAuthorization", "functionalType"}
JOB_OUTPUT = {"uid", "generation", "createTime", "updateTime", "creator", "lastModifier",
              "observedGeneration", "terminalCondition", "conditions", "executionCount",
              "latestCreatedExecution", "reconciling", "satisfiesPzs"}


class Drift(ValueError):
    """Only report fixed diagnostics, never response bodies or live environment values."""


def check(ok, message):
    if not ok:
        raise Drift(message)


def only(obj, allowed, path):
    extra = obj.keys() - allowed
    if extra:
        fields = sorted(k for k in extra if re.fullmatch("[a-zA-Z][a-zA-Z0-9]*", k))
        raise Drift(f"{path} 有額外欄位 {', '.join(fields) or 'unknown'}。")


def ready(name, resource):
    check(resource["name"] in (name, name.replace(PROJECT, NUMBER)), "name 不符。")
    check(isinstance(resource["etag"], str) and resource["etag"].strip(), "缺少 etag。")
    check(not resource.get("deleteTime") and not resource.get("expireTime")
          and not resource.get("reconciling"), "資源正在刪除或 reconciling。")
    check(resource["generation"] == resource["observedGeneration"]
          and re.fullmatch("[1-9][0-9]*", str(resource["generation"])), "generation 與 observedGeneration 不符。")
    # v2 declares terminalCondition on both resources. For a Job without it,
    # require one explicit Ready signal. Never override a failed terminal state.
    conditions = [c for c in resource.get("conditions", []) if c.get("type") == "Ready"]
    if "terminalCondition" in resource or name == WEB:
        conditions.append(resource["terminalCondition"])
    else:
        check(len(conditions) == 1, "缺少 terminalCondition 或唯一的 Ready condition。")
    check(all(c["state"] == "CONDITION_SUCCEEDED" for c in conditions), "terminalCondition 或 Ready 未成功。")


def environment(web, pins):
    values = {"DRAPO_COMPONENT": "web" if web else "worker", "DRAPO_ORIGIN": ORIGIN}
    secrets = {"DATABASE_URL": "db_version", "DRAPO_TRANSFER_LOOKUP_KEY": "lookup_version"}
    if web:
        values["DRAPO_JOB"] = "drapo-worker"
        secrets.update(DJANGO_SECRET_KEY="django_version", DRAPO_INITIAL_ADMIN="admin_version")
    else:
        secrets.update(CLOUSD_API_KEY="clousd_version", VMOS_CREDENTIALS="vmos_version",
                       OPENROUTER_API_KEY="openrouter_version")
    env = {k: {"name": k, "value": v} for k, v in values.items()}
    for key, pin in secrets.items():
        ref = {"secret": release.SECRET_NAMES[pin], "version": str(pins[pin])}
        env[key] = {"name": key, "valueSource": {"secretKeyRef": ref}}
    return env


def web_template(service):
    t = service["template"]
    scaling = service.get("scaling", {})
    # This checks the invoker setting, not owner-managed IAM bindings.
    check(service.get("invokerIamDisabled", False) is False, "invokerIamDisabled 必須為 false。")
    check(service.get("ingress", "INGRESS_TRAFFIC_ALL") == "INGRESS_TRAFFIC_ALL", "ingress 不符。")
    for field in ("defaultUriDisabled", "iapEnabled", "sshEnabled", "customAudiences",
                  "multiRegionSettings", "buildConfig"):
        check(not service.get(field), f"{field} 不符。")
    # Terraform caps revision scaling. A simultaneous service-wide ceiling
    # cannot increase that cap. The image PATCH must leave both policies intact.
    check(scaling.get("scalingMode", "AUTOMATIC") in {"AUTOMATIC", "SCALING_MODE_UNSPECIFIED"}
          and scaling.get("minInstanceCount", 0) == 0, "服務必須自動擴縮，最少零個實例。")
    revision_scale = t["scaling"]
    check(revision_scale.get("minInstanceCount", 0) == 0 and revision_scale["maxInstanceCount"] == 2,
          "版本的 scaling 必須為零至兩個實例。")
    check(t["maxInstanceRequestConcurrency"] == 32, "maxInstanceRequestConcurrency 必須為 32。")
    check(t.get("timeout", "300s") == "300s", "Web timeout 必須為 300s。")
    # An omitted traffic spec also means 100% latest. Status uses a short revision name.
    revision = service["latestReadyRevision"]
    short = revision.rsplit("/", 1)[-1]
    check(revision == service["latestCreatedRevision"] and re.fullmatch("drapo-web-[a-z0-9-]+", short),
          "latestReadyRevision 與 latestCreatedRevision 不符。")
    check(service.get("traffic", []) in ([], [LATEST]) and len(service["trafficStatuses"]) == 1,
          "traffic 必須把全部流量送到最新就緒版本。")
    status = service["trafficStatuses"][0]
    check(status["type"] == LATEST["type"] and status["percent"] == 100 and not status.get("tag")
          and status["revision"] in (revision, short), "trafficStatuses 與最新就緒版本不符。")
    only(t, METADATA | {"containers", "serviceAccount", "scaling", "timeout",
                        "maxInstanceRequestConcurrency", "executionEnvironment"}, "template")
    return t


def job_template(job):
    # Unlike Services, Jobs have no updateMask. Refuse unknown inputs and especially
    # startExecutionToken/runExecutionToken, which would also start a new execution.
    execution = job["template"]
    t = execution["template"]
    only(job, JOB_FIELDS | JOB_OUTPUT, "Job")
    only(execution, METADATA | {"taskCount", "parallelism", "template"}, "template")
    only(t, {"containers", "serviceAccount", "maxRetries", "timeout", "executionEnvironment"}, "template.template")
    check(t.get("executionEnvironment", "EXECUTION_ENVIRONMENT_GEN2") == "EXECUTION_ENVIRONMENT_GEN2",
          "executionEnvironment 不符。")
    # maxRetries is a oneof. Omitting it means three retries, not zero.
    check(execution["taskCount"] == execution["parallelism"] == 1, "taskCount 和 parallelism 必須為 1。")
    check(t["maxRetries"] == 0 and t["timeout"] == "21600s", "maxRetries 必須為零，timeout 必須為 21600s。")
    return t


def validate(name, resource, pins, images):
    web = name == WEB
    component = "web" if web else "worker"
    ready(name, resource)
    t = web_template(resource) if web else job_template(resource)
    check(t["serviceAccount"] == f"drapo-{component}@{PROJECT}.iam.gserviceaccount.com", "serviceAccount 不符。")
    check(len(t["containers"]) == 1, "containers 必須只有一個容器。")
    container = t["containers"][0]
    check(container["image"] in images, "image 倉庫或 digest 不符。")
    fields = {"image", "name", "resources", "env"}
    if web:
        fields.update(("ports", "startupProbe"))
        check(len(container["ports"]) == 1, "ports 必須只有一個連接埠。")
        port = container["ports"][0]
        check(port["containerPort"] == 8080 and port.get("name", "http1") in ("", "http1"),
              "ports 必須使用 HTTP/1 和 8080。")
        # Cloud Run may materialize its default TCP startup probe.
        if "startupProbe" in container:
            probe = container["startupProbe"]
            check(probe.get("initialDelaySeconds", 0) == 0 and probe["timeoutSeconds"] == 240
                  and probe["periodSeconds"] == 240 and probe["failureThreshold"] == 1
                  and probe["tcpSocket"].get("port", 8080) == 8080, "startupProbe 不符。")
    only(container, fields, "containers[0]")
    resources = container["resources"]
    cpu, memory = ("1", "1Gi") if web else ("2", "4Gi")
    check(resources["limits"] in ({"cpu": cpu, "memory": memory}, {"cpu": cpu + "000m", "memory": memory})
          and resources.get("cpuIdle", False) is web, "resources.limits 或 cpuIdle 不符。")
    env = container["env"]
    actual = {e["name"]: e for e in env}
    expected = environment(web, pins)
    check(len(env) == len(actual) and actual.keys() == expected.keys(), "env 名稱不符或重複。")
    for key, value in expected.items():
        check(actual[key] == value, f"env.{key} 參數或密鑰版本不符。")
    return container


def read(name, token, pins, images):
    resource = release.get(API + name, token)
    label = name.rsplit("/", 1)[-1]
    try:
        return resource, validate(name, resource, pins, images)
    except KeyError as exc:
        raise Drift(f"{label} 缺少欄位 {exc.args[0]}。") from None
    except Drift as exc:
        raise Drift(f"{label} {exc}") from None


def update(name, resource, container, image, token):
    # A repeated field must end the mask. Send the complete validated list.
    url = API + name
    container["image"] = image
    if name == WEB:
        url += "?updateMask=template.containers"
        body = {"name": resource["name"], "etag": resource["etag"], "template": {"containers": [container]}}
    else:
        body = {k: v for k, v in resource.items() if k in JOB_FIELDS}
    request = Request(url, method="PATCH", data=json.dumps(body).encode(),
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    subprocess.run(["bash", str(Path(__file__).with_name("current-main.sh"))], check=True, timeout=30,
                   env={k: os.environ[k] for k in ("PATH", "GH_TOKEN", "GITHUB_SHA")})
    with build_opener(release.NoRedirect).open(request, timeout=30) as response:
        op = json.load(response)
    operation = op["name"]
    check(re.fullmatch(rf"projects/({PROJECT}|{NUMBER})/locations/{REGION}/operations/[\w-]+", operation),
          "Cloud Run 操作名稱不符。")
    deadline = time.monotonic() + 360
    while op.get("done") is not True:
        check(time.monotonic() < deadline, "等候 Cloud Run 更新逾時。")
        time.sleep(2)
        op = release.get(API + operation, token)
        check(op["name"] == operation, "Cloud Run 操作名稱不符。")
    check("error" not in op and op.get("response", {}).get("name") in (name, name.replace(PROJECT, NUMBER)),
          "Cloud Run 更新失敗。")


def report(message):
    print(message, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            print(message, file=out)


def deploy(token, pins, target):
    check(os.environ["GH_TOKEN"], "缺少 GH_TOKEN。")
    old = REPO + release.digest(os.environ["PREVIOUS_SHA"], token)
    # Check both before either write. Keep the original etags through the rollout.
    live = {name: read(name, token, pins, {old, target}) for name in (WORKER, WEB)}
    for name, (resource, container) in live.items():
        label = name.rsplit("/", 1)[-1]
        if container["image"] == target:
            report(f"- {label} 已是目標版本，略過更新。")
            continue
        report(f"- 正在更新 {label}。")
        update(name, resource, container, target, token)
        if name == WORKER:
            read(WORKER, token, pins, {target})
            report("- drapo-worker 已更新並就緒。")


def verify(token, pins, target):
    # Re-read both even after a successful PATCH or a skipped component.
    for name in (WORKER, WEB):
        resource, _ = read(name, token, pins, {target})
        line = f"- {resource['name']} generation={resource['generation']}"
        if name == WEB:
            line += " latestReadyRevision=" + resource["latestReadyRevision"].rsplit("/", 1)[-1]
            service_max = resource.get("scaling", {}).get("maxInstanceCount", 0)
            if isinstance(service_max, int):
                line += f" serviceMax={service_max} revisionMax=2 concurrency=32"
        report(line)


def main():
    if sys.argv[1:] not in ([], ["verify"]):
        sys.exit("用法 python3 infra/deploy_app.py [verify]")
    readonly = sys.argv[1:] == ["verify"]
    try:
        check(os.environ["PROJECT_NUMBER"] == NUMBER == release.NUMBER and PROJECT == release.PROJECT,
              "PROJECT_NUMBER 或專案不符。")
        sha, token = os.environ["GITHUB_SHA"], os.environ["STATE_TOKEN"]
        pins = release.release(sha, token)
        target = REPO + pins["digest"]
        report(f"### Cloud Run · {sha} · {pins['digest']}")
        if not readonly:
            deploy(token, pins, target)
        verify(token, pins, target)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, HTTPException, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, Drift) else "未能核對版本或完成 Cloud Run 操作。"
        if isinstance(exc, HTTPError):
            reason += f" HTTP {exc.code}。"
        if readonly:
            report(f"- 唯讀核對失敗。{reason} 請核對 Cloud Run 與 Terraform 設定。")
        else:
            report(f"- {reason} 可能只有部分服務完成更新。待操作結束後，若仍是 main 最新提交可重跑。"
                   "若設定或版本不符，請手動執行完整 Terraform 部署。")
        sys.exit(1)


if __name__ == "__main__":
    main()
