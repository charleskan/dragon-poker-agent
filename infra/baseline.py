"""Find the last verified production deployment, not just the last push or preview."""
import json
import os
import re
import subprocess

ACTIONS = "repos/charleskan/dragon-poker-agent/actions"


def github(path):
    return json.loads(subprocess.check_output(["gh", "api", f"{ACTIONS}/{path}"], timeout=12))


def verified(job):
    if job["conclusion"] != "success":
        return False
    if job["name"] in {"apply", "deploy_app"}:
        return True
    # An infrastructure-only change can leave the runtime digest unchanged.
    return job["name"] == "plan" and any(
        step["name"] == "Verify unchanged production" and step["conclusion"] == "success"
        for step in job["steps"]
    )


def deployed(fetch=github):
    # A failed/cancelled rollout may have changed just one component. Use the
    # full reconciliation path in that case, or if the history is too short.
    runs = fetch("workflows/drapo-apply.yml/runs?branch=main&per_page=10")["workflow_runs"]
    for run in runs:
        if run["status"] != "completed":
            continue
        if run["conclusion"] != "success":
            return ""
        if (run["head_branch"] != "main" or run["event"] not in {"push", "workflow_dispatch"}
                or run["path"] != ".github/workflows/drapo-apply.yml"
                or run["actor"]["id"] != 71898304 or run["triggering_actor"]["id"] != 71898304):
            continue
        jobs = fetch(f"runs/{int(run['id'])}/jobs?filter=latest&per_page=100")["jobs"]
        if any(verified(job) and job["head_sha"] == run["head_sha"] for job in jobs):
            sha = run["head_sha"]
            return sha if re.fullmatch("[0-9a-f]{40}", sha) else ""
    return ""


if __name__ == "__main__":
    try:
        base = deployed()
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        base = ""
    print(f"Production baseline: {base or 'unknown, running all checks and Terraform'}")
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print(f"base_sha={base}", file=out)
