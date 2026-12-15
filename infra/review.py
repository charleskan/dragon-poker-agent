"""Bind approval to the exact commit, target, values and actions, never the plan timestamp."""
import hashlib
import hmac
import json
import os
import sys

ALLOWED = {
    "google_artifact_registry_repository.images": "映像倉庫",
    "google_storage_bucket.profiles": "私人範本儲存空間",
    **{f'google_secret_manager_secret.config["drapo-{key}"]': f"空白密鑰容器 {key}"
       for key in ("clousd-api-key", "database-url", "django-secret")},
    'module.runtime["prod"].google_cloud_run_v2_service.web': "私人 Console",
    'module.runtime["prod"].google_cloud_run_v2_job.worker': "手動工作",
}


def review(plan, sha, number):
    if plan.get("errored") or not plan.get("complete", True):
        raise ValueError("計劃未完成。")
    changes = []
    lines = []
    for item in sorted(plan["resource_changes"], key=lambda r: r["address"]):
        address = item["address"]
        change = item["change"]
        actions = change["actions"]
        if address not in ALLOWED or actions not in (["no-op"], ["create"], ["update"]):
            raise ValueError("計劃包括未授權資源、刪除或取代。")
        after = change["after"]
        if after.get("project") != "drapo-prod-12345":
            raise ValueError("專案不符。")
        if item["type"] == "google_storage_bucket" and (
            not after.get("uniform_bucket_level_access")
            or after.get("public_access_prevention") != "enforced"
        ):
            raise ValueError("儲存空間必須保持私人。")
        if item["type"] == "google_cloud_run_v2_service" and after.get("invoker_iam_disabled") is not False:
            raise ValueError("Console 必須啟用 IAM。")
        changes.append(item)
        if actions != ["no-op"]:
            verb = "新增" if actions == ["create"] else "更新"
            lines.append(f"- {verb} {ALLOWED[address]}")
    payload = [sha, number, changes, plan.get("output_changes", {}), plan.get("resource_drift", [])]
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return fingerprint, lines


def main():
    fingerprint, lines = review(json.load(sys.stdin), os.environ["GITHUB_SHA"], os.environ["PROJECT_NUMBER"])
    applying = sys.argv[1] == "apply"
    if applying and not hmac.compare_digest(os.environ.get("APPROVAL", ""), fingerprint):
        sys.exit("版本或變更內容已改動。請重新執行預覽。")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print("### drapo-prod-12345 · 東京", file=out)
        print("版本 " + os.environ["GITHUB_SHA"], file=out)
        print("\n".join(lines) or "沒有變更。", file=out)
        if lines and not applying:
            print("\n如同意上述變更，請在「Drapo 2 · 確認部署」輸入以下確認碼。\n", file=out)
            print(f"\n    {fingerprint}\n", file=out)


if __name__ == "__main__":
    main()
