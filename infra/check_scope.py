"""Select offline checks and delivery independently, relative to the deployed tree."""
import json
import os
import re
import subprocess


ALL = {"test", "app", "postgres", "browser"}
# Only single-category diffs qualify for reduced coverage.
TARGETED = {
    "docs": set(),
    "unit": {"app"},
    "agent": {"app"},
    "ui": {"browser"},
    "browser-tests": {"browser"},
    "portal-tests": {"app", "postgres", "browser"},
    "portal": {"app", "postgres", "browser"},
}


def category(path):
    if re.fullmatch(r"(?:docs/)?[A-Za-z0-9_-]+\.md|docs/[A-Za-z0-9_-]+\.png", path):
        return "docs"
    if re.fullmatch(r"(?:tests|scripts)/test_[A-Za-z0-9_]+\.py", path):
        return "unit"
    if path in {"scripts/iteration_report.py", "scripts/iterate.py"}:
        return "unit"
    if path in {"scripts/check_web.py", "scripts/check_web.cjs"}:
        return "browser-tests"
    if path == "portal/qa_settings.py" or re.fullmatch(r"portal/test[A-Za-z0-9_]*\.py", path):
        return "portal-tests"

    # Keep runtime paths within Dockerfile.cloud and its context allowlist.
    if re.fullmatch(r"drapo/[A-Za-z0-9_]+\.py", path):
        return "agent"
    if path == "desktop/scenes.js" or re.fullmatch(
            r"portal/static/(?:[A-Za-z0-9_-]+\.(?:js|css|html|svg)|hero(?:-hd|-playing)?\.webp)", path):
        return "ui"
    if re.fullmatch(r"portal/[A-Za-z0-9_]+\.py", path):
        return "portal"
    if re.fullmatch(r"portal/migrations/[A-Za-z0-9_]+\.py", path) or path in {
        "requirements.txt", "requirements-cloud.txt", "requirements-stream.txt", "requirements-web.txt",
        "Dockerfile.cloud", "Dockerfile.cloud.dockerignore", "manage.py", "model/pve.npz", "model/skills.npz", "model/vmos_labels.json",
        "scripts/dashboard.py", "scripts/farm.py", "scripts/play_session.py", "scripts/google_play.py",
        "scripts/vmos_android.py", "scripts/vmos_clipboard.py", "scripts/vmos_askpass",
    }:
        return "runtime"
    return "infra"


def classify(paths):
    kinds = {category(path) for path in paths}
    if not kinds or "infra" in kinds:
        return "infra", ALL
    route = "skip" if kinds <= {"docs", "unit", "browser-tests", "portal-tests"} else "app"
    checks = TARGETED.get(kinds.pop(), ALL) if len(kinds) == 1 else ALL
    return route, checks


def changed_paths(event, base):
    if event not in {"push", "pull_request"} or not re.fullmatch("[0-9a-f]{40}", base):
        return []
    try:
        subprocess.run(["git", "merge-base", "--is-ancestor", base, "HEAD"], check=True, stderr=subprocess.PIPE)
        # Compare the actual checkout (including a PR merge), keeping both sides of renames.
        diff = subprocess.check_output([
            "git", "diff", "--no-renames", "--name-only", "-z", "--ignore-submodules=none", base, "HEAD", "--",
        ], stderr=subprocess.PIPE)
    except (OSError, subprocess.CalledProcessError):
        return []
    return [os.fsdecode(path) for path in diff.split(b"\0") if path]


def expected_results(route, checks):
    return {job: "success" if job in checks else "skipped" for job in ALL} | {
        "scope": "success", "image": "skipped" if route == "skip" else "success",
    }


if __name__ == "__main__":
    paths = changed_paths(os.environ["GITHUB_EVENT_NAME"], os.environ.get("BASE_SHA", ""))
    route, checks = classify(paths)
    expected = expected_results(route, checks)
    summary = f"Compared {len(paths)} paths" if paths else "No verified diff, using full checks"
    print(f"{summary}. Delivery {route}. Expected results {expected}")
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print(f"route={route}", file=out)
        print(f"expected={json.dumps(expected, sort_keys=True)}", file=out)
