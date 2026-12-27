"""Run a predeclared Drapo experiment. No deployments, account edits or implicit retries."""
import argparse
import fcntl
from getpass import getpass
import json
import math
import os
from pathlib import Path
from time import sleep
from uuid import uuid4

import httpx

from scripts.iteration_report import report

ENDPOINT = "https://drapo-web-481892049079.asia-northeast1.run.app/mcp/test"


def tool(client, name, **arguments):
    response = client.post(ENDPOINT, json=dict(jsonrpc="2.0", id=str(uuid4()), method="tools/call",
                                               params=dict(name=name, arguments=arguments)))
    response.raise_for_status()
    rpc = response.json()
    if "error" in rpc:
        raise RuntimeError(rpc["error"]["message"])
    result = rpc["result"]
    text = result["content"][0]["text"]
    if result.get("isError"):
        raise RuntimeError(text[:300])
    data = json.loads(text)
    if name == "get_test_scope" and "original_device_available" in data:
        return data
    if "job_id" not in data:
        raise RuntimeError(data.get("detail", "Missing job ID"))
    return data


def save(path, state):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, allow_nan=False))
    temp.replace(path)


def run(plan, path, call, pause=sleep):
    """Restart with the same plan and journal after network loss or interruption."""
    if not plan or any(b["cohort"] not in ("cold", "warm", "holdout") or not b["stage"] for b in plan):
        raise ValueError("Declare the stage and cohort for each batch")
    for batch in plan:
        baseline = batch.get("baseline_seconds_per_round")
        if baseline is not None and (type(baseline) not in (float, int) or not math.isfinite(baseline) or baseline <= 0):
            raise ValueError("Expected a positive baseline")
    development = {b["stage"] for b in plan if b["cohort"] != "holdout"}
    if any(b["stage"] in development for b in plan if b["cohort"] == "holdout"):
        raise ValueError("Holdout overlaps development")
    state = json.loads(path.read_text()) if path.exists() else dict(plan=plan, records=[])
    if state["plan"] != plan:
        raise ValueError("Cannot change an experiment in progress")
    records = state["records"]
    while len(records) < len(plan):
        if records:
            summary = report(records)
            last = summary["batches"][-1]
            if summary["accepted"] or not last["complete"] or not last["version"]:
                break
            # Keep legacy performance thresholds in the report. A successful
            # exploratory route can require more reasoning than a familiar one.
            if last["system2_usd_per_win"] is None or "missing_experiment_labels" in last["reasons"]:
                break
        batch = plan[len(records)]
        pending = state.setdefault("pending", {"nonce": str(uuid4())})
        if "job_id" not in pending:
            save(path, state)
            result = call("start_test_run", nonce=pending["nonce"], stage_id=batch["stage"])
            pending["job_id"] = result["job_id"]
            save(path, state)
        job_id = pending["job_id"]
        print("job", job_id, flush=True)
        while True:
            job = call("get_job_log", job_id=job_id)
            if job["job_id"] != job_id or job["id"] != batch["stage"]:
                raise ValueError("Job or stage mismatch")
            if not job["active"]:
                break
            pause(15)
        # No incident frames, raw decisions, or bearer tokens in the ledger.
        job = {k: job[k] for k in ("job_id", "created", "active", "action", "id", "result", "count", "done",
                                   "victories", "seconds", "usage", "usage_total", "worker_version") if k in job}
        records.append(dict(cohort=batch["cohort"], version=job.get("worker_version"), job=job,
                            baseline_seconds_per_round=batch.get("baseline_seconds_per_round")))
        del state["pending"]
        save(path, state)
    return report(records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", nargs="?", type=Path, help="JSON array of batches")
    parser.add_argument("--scope", action="store_true", help="Read the grant without starting a job")
    parser.add_argument("--stop", action="store_true", help="Stop this experiment's active job only")
    parser.add_argument("--report", action="store_true", help="Read saved metrics offline")
    args = parser.parse_args()
    if args.scope and (args.stop or args.report or args.plan):
        parser.error("Use --scope by itself")
    if not args.scope and not args.plan:
        parser.error("Expected a plan file")
    path = args.plan.with_suffix(".progress.json") if args.plan else None
    if args.report:
        print(json.dumps(report(json.loads(path.read_text())["records"]), indent=2))
        return
    token = os.getenv("DRAPO_TEST_TOKEN") or getpass("Drapo test token: ")
    if not token.startswith("drapo_test_"):
        parser.error("A dedicated test grant is required")
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}
    with httpx.Client(headers=headers, timeout=30, trust_env=False) as client:
        if args.scope:
            scope = tool(client, "get_test_scope")
            for stage in scope["stages"]:
                cost = stage.get("stp")
                stage["batch_stp"] = cost * scope["rounds"] if type(cost) is int and cost > 0 else None
            print(json.dumps(scope, ensure_ascii=False, indent=2))
            return
        if args.stop:
            pending = json.loads(path.read_text()).get("pending", {})
            if not pending.get("job_id"):
                parser.error("No acknowledged active job in this ledger")
            print(tool(client, "stop_test_run", job_id=pending["job_id"]))
            return
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            summary = run(json.loads(args.plan.read_text()), path, lambda name, **kw: tool(client, name, **kw))
            print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
