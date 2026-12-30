import hashlib
import hmac
import json
import os
import re
import sys
from datetime import datetime

PROJECT = "drapo-prod-12345"
NUMBER = "481892049079"
REGION = "asia-northeast1"
WEB = 'module.runtime["prod"].google_cloud_run_v2_service.web'
WORKER = 'module.runtime["prod"].google_cloud_run_v2_job.worker'
ALLOWED = {WEB: "私人 Console", WORKER: "共用 Worker"}
ORIGIN = f"https://drapo-web-{NUMBER}.{REGION}.run.app"
REPO = f"{REGION}-docker.pkg.dev/{PROJECT}/drapo/app@"


def runtime(item, pins):
    address = item["address"]
    data = item["change"]["after"]
    web = address == WEB
    component = "web" if web else "worker"
    if (data.get("project") != PROJECT or data.get("location") != REGION or
            data.get("name") != "drapo-" + component or data.get("deletion_protection") is not True or
            item["type"] != ("google_cloud_run_v2_service" if web else "google_cloud_run_v2_job")):
        raise ValueError("專案或服務名稱不符。")
    template, = data["template"]
    expected = {"DRAPO_COMPONENT": component, "DRAPO_ORIGIN": ORIGIN}
    secrets = {"DATABASE_URL": "drapo-database-url", "DRAPO_TRANSFER_LOOKUP_KEY": "drapo-transfer-lookup-key"}
    if web:
        scale, = template["scaling"]
        if (data.get("invoker_iam_disabled") is not False or scale.get("min_instance_count") != 0
                or scale.get("max_instance_count") != 2):
            raise ValueError("Console 必須啟用 IAM 並限制為零至兩個實例。")
        expected["DRAPO_JOB"] = "drapo-worker"
        secrets.update(DJANGO_SECRET_KEY="drapo-django-secret", DRAPO_INITIAL_ADMIN="drapo-initial-admin")
    else:
        if template.get("task_count") != 1 or template.get("parallelism") != 1:
            raise ValueError("只可啟動單一工作。")
        template, = template["template"]
        if template.get("max_retries") != 0 or template.get("timeout") != "21600s":
            raise ValueError("Worker 不可自動重試，每次最多六小時。")
        secrets["CLOUSD_API_KEY"] = "drapo-clousd-api-key"
        secrets["VMOS_CREDENTIALS"] = "drapo-vmos-credentials"
        secrets["OPENROUTER_API_KEY"] = "drapo-openrouter-key"
    if template.get("service_account") != f"drapo-{component}@{PROJECT}.iam.gserviceaccount.com":
        raise ValueError("執行身份不符。")
    container, = template["containers"]
    resources, = container["resources"]
    limits = {"cpu": "1", "memory": "1Gi"} if web else {"cpu": "2", "memory": "4Gi"}
    if resources.get("limits") != limits or (web and resources.get("cpu_idle") is not True):
        raise ValueError("運算資源設定與預期不符。")
    image = container["image"]
    if (not re.fullmatch(re.escape(REPO) + r"sha256:[0-9a-f]{64}", image)
            or container.get("command") or container.get("args") or container.get("volume_mounts")):
        raise ValueError("容器或映像不符。")
    env = {r["name"]: r for r in container["env"]}
    if len(env) != len(container["env"]) or set(env) != set(expected) | set(secrets):
        raise ValueError("環境變數不符。")
    for key, value in expected.items():
        if env[key].get("value") != value or env[key].get("value_source"):
            raise ValueError("服務參數不符。")
    for key, name in secrets.items():
        source, = env[key]["value_source"]
        ref, = source["secret_key_ref"]
        if (env[key].get("value") or ref["secret"] != name or not re.fullmatch("[1-9][0-9]*", ref["version"])
                or key in pins and ref["version"] != str(pins[key])):
            raise ValueError("密鑰參照不符。")
    return image


def review(plan, sha, number, release):
    if number != NUMBER or plan.get("errored") or not plan.get("complete", True):
        raise ValueError("專案號碼不符或計劃未完成。")
    pins = {"OPENROUTER_API_KEY": release.get("openrouter_version"),
            "DRAPO_TRANSFER_LOOKUP_KEY": release.get("lookup_version")}
    if any(type(version) is not int or version < 1 for version in pins.values()):
        raise ValueError("密鑰版本不符。")
    changes = []
    lines = []
    images = set()
    for item in sorted(plan["resource_changes"], key=lambda r: r["address"]):
        address = item["address"]
        actions = item["change"]["actions"]
        if address not in ALLOWED or actions not in (["no-op"], ["create"], ["update"]):
            raise ValueError("計劃包括未授權資源、刪除或取代。")
        images.add(runtime(item, pins))
        changes.append(item)
        if actions != ["no-op"]:
            verb = "新增" if actions == ["create"] else "更新"
            lines.append(f"- {verb} {ALLOWED[address]}")
    if images != {REPO + release["digest"]} or len(changes) != 2 or {r["address"] for r in changes} != set(ALLOWED):
        raise ValueError("兩個服務必須使用本次提交的映像。")
    payload = [sha, number, changes, plan.get("output_changes", {}), plan.get("resource_drift", [])]
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return fingerprint, lines


def latest_worker(plan):
    def utc(value):
        if not isinstance(value, str):
            return
        match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(?:Z|\+00:00)", value, re.ASCII)
        if match:
            try:
                stamp = datetime.fromisoformat(match[1])
            except ValueError:
                return
            return f"{stamp.isoformat()}.{(match[2] or '').ljust(9, '0')}Z"

    line = "- Worker 僅最近一次執行（不判斷結果）"
    before = next(r["change"].get("before") for r in plan["resource_changes"] if r["address"] == WORKER)
    rows = before.get("latest_created_execution") if isinstance(before, dict) else None
    if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict):
        created = utc(rows[0].get("create_time"))
        completed = utc(rows[0].get("completion_time"))
        if created:
            line += f" 建立 {created}"
            if completed and completed >= created:
                return f"{line} 已有結束時間 {completed}"
    return line + " 終止狀態未知"


def main():
    mode, = sys.argv[1:]
    if mode not in ("plan", "verify", "apply"):
        sys.exit("未知計劃步驟。")
    release = json.loads(os.environ["TF_VAR_release"])
    plan = json.load(sys.stdin)
    fingerprint, lines = review(plan, os.environ["GITHUB_SHA"], os.environ["PROJECT_NUMBER"], release)
    if mode == "plan":
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            print(f"fingerprint={fingerprint}", file=out)
            print("changed=" + ("true" if lines else "false"), file=out)
    elif not lines or not hmac.compare_digest(os.environ.get("EXPECTED_PLAN", ""), fingerprint):
        sys.exit("計劃已改動或沒有變更，停止套用。可重新執行完整工作流程。")
    if mode == "verify":
        return
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print("### drapo-prod-12345 · 東京", file=out)
        print("版本 " + os.environ["GITHUB_SHA"], file=out)
        print("\n".join(lines) or "沒有變更。", file=out)
        if mode == "plan":
            line = latest_worker(plan)
            print(line)
            print(line, file=out)


if __name__ == "__main__":
    main()
