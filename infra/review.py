"""Bind owner approval to the code, images, secret references, state and exact changes."""
import hashlib
import hmac
import json
import os
import re
import sys

PROJECT = "drapo-prod-12345"
NUMBER = "481892049079"
REGION = "asia-northeast1"
WEB = 'module.runtime["prod"].google_cloud_run_v2_service.web'
WORKER = 'module.runtime["prod"].google_cloud_run_v2_job.worker'
ALLOWED = {WEB: "私人 Console", WORKER: "共用 Worker"}
ORIGIN = f"https://drapo-web-{NUMBER}.{REGION}.run.app"
REPO = f"{REGION}-docker.pkg.dev/{PROJECT}/drapo/app@"


def runtime(item):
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
    secrets = {"DATABASE_URL": "drapo-database-url"}
    if web:
        if data.get("invoker_iam_disabled") is not False or template["scaling"][0]["min_instance_count"] != 0:
            raise ValueError("Console 必須啟用 IAM 並可縮減至零。")
        expected["DRAPO_JOB"] = "drapo-worker"
        secrets.update(DJANGO_SECRET_KEY="drapo-django-secret", DRAPO_INITIAL_ADMIN="drapo-initial-admin")
    else:
        if template.get("task_count") != 1 or template.get("parallelism") != 1:
            raise ValueError("只可啟動單一工作。")
        template, = template["template"]
        if template.get("max_retries") != 0:
            raise ValueError("Worker 不可自動重試。")
        expected["DRAPO_VISION_MODEL"] = "gemini-3.1-flash-lite"
        secrets["CLOUSD_API_KEY"] = "drapo-clousd-api-key"
    if template.get("service_account") != f"drapo-{component}@{PROJECT}.iam.gserviceaccount.com":
        raise ValueError("執行身份不符。")
    container, = template["containers"]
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
        if env[key].get("value") or ref["secret"] != name or not re.fullmatch("[1-9][0-9]*", ref["version"]):
            raise ValueError("密鑰參照不符。")
    return image


def review(plan, sha, number):
    if number != NUMBER or plan.get("errored") or not plan.get("complete", True):
        raise ValueError("專案號碼不符或計劃未完成。")
    changes = []
    lines = []
    images = set()
    for item in sorted(plan["resource_changes"], key=lambda r: r["address"]):
        address = item["address"]
        actions = item["change"]["actions"]
        if address not in ALLOWED or actions not in (["no-op"], ["create"], ["update"]):
            raise ValueError("計劃包括未授權資源、刪除或取代。")
        images.add(runtime(item))
        changes.append(item)
        if actions != ["no-op"]:
            verb = "新增" if actions == ["create"] else "更新"
            lines.append(f"- {verb} {ALLOWED[address]}")
    if len(images) != 1 or len(changes) != 2 or {r["address"] for r in changes} != set(ALLOWED):
        raise ValueError("兩個服務必須使用同一映像。")
    payload = [sha, number, changes, plan.get("output_changes", {}), plan.get("resource_drift", [])]
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return fingerprint, lines


def main():
    fingerprint, lines = review(json.load(sys.stdin), os.environ["GITHUB_SHA"], os.environ["PROJECT_NUMBER"])
    applying = sys.argv[1] in ("verify", "apply")
    if applying and not hmac.compare_digest(os.environ.get("APPROVAL", ""), fingerprint):
        sys.exit("版本或變更內容已改動。請重新執行預覽。")
    if sys.argv[1] == "verify":
        return
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print("### drapo-prod-12345 · 東京", file=out)
        print("版本 " + os.environ["GITHUB_SHA"], file=out)
        print("\n".join(lines) or "沒有變更。", file=out)
        if lines and not applying:
            print("\n如同意上述變更，請在「Drapo 2 · 確認部署」輸入以下確認碼。\n", file=out)
            print(f"\n    {fingerprint}\n", file=out)


if __name__ == "__main__":
    main()
