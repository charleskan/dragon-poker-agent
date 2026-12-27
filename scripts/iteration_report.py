"""Offline report for Drapo MCP get_job_log exports.

python -m scripts.iteration_report runs.jsonl [more.json ...]

One record per job, with version (64 hex worker source hash), cohort (cold, warm or holdout), job
(get_job_log response) and optionally baseline_seconds_per_round. Raw logs
without experiment labels can be inspected but cannot qualify. Declare the
split before testing. A job cannot prove its own memory was cold or that a
victory counter corresponds to a real win.

The legacy acceptance check requires three consecutive complete warm/holdout jobs on
the same worker version, including both cohorts and no holdout stage used
for development on that version. Each needs matching victory counts, >=90%
navigation replay, >=98% replay success, <=2 model calls and <=US$0.02
per completed round. Runtime per round may exceed the supplied baseline
(or the same stage's first prior version mean) by at most 10%.
"""
import argparse
from collections import defaultdict
from datetime import datetime
import json
import math
from pathlib import Path
import re


def _ratio(value, denominator):
    return value / denominator if denominator else None


def _metrics(jobs):
    """Aggregate counts before division, charging failures against completed rounds."""
    totals = [j.get("usage_total", {}) for j in jobs]

    def total(key):
        return sum(t.get(key, 0) for t in totals)

    def rate(key, denominator_key, *, complement=False):
        if not all(key in t and denominator_key in t for t in totals):
            return None
        denominator = total(denominator_key) + (total(key) if complement else 0)
        return _ratio(100 * total(key), denominator)

    done = sum(j.get("done", 0) for j in jobs)
    count = sum(j.get("count", 0) for j in jobs)
    priced = all("micro_usd" in t and t.get("unpriced") == 0 for t in totals)
    wins = [j.get("victories") for j in jobs]
    valid = all(type(w) is int and 0 <= w <= j.get("done", 0) <= j.get("count", 0)
                for w, j in zip(wins, jobs))
    victories = sum(wins) if valid else None
    measured = all("calls" in t for t in totals)
    timed = all(j.get("seconds", 0) > 0 for j in jobs)
    return dict(jobs=len(jobs), done=done, count=count, victories=victories,
                system2_usd_per_win=_ratio(total("micro_usd"), victories * 1_000_000)
                if priced and victories else None,
                completion_percent=100 * done / count if count else None,
                seconds_per_round=_ratio(sum(j["seconds"] for j in jobs), done) if timed else None,
                calls_per_round=_ratio(total("calls"), done) if measured else None,
                known_micro_usd=total("micro_usd"), unpriced=total("unpriced"),
                usd_per_round=_ratio(total("micro_usd"), done * 1_000_000) if priced else None,
                navigation_replay_percent=rate("nav_replays", "navigation", complement=True),
                replay_success_percent=rate("replay_success", "replayed"),
                graph_hit_percent=rate("graph_hits", "graph_predictions"),
                result_replay_percent=rate("result_replays", "outcome", complement=True),
                adaptive_hits=total("adaptive_hits"), waits=total("wait"))


def _complete(job):
    return (job.get("action") == "run" and job.get("result") == "success" and not job.get("active")
            and job.get("count", 0) > 0 and job.get("done") == job["count"] == job.get("victories"))


def _reasons(job, metrics, baseline):
    reasons = []
    if not _complete(job):
        reasons.append("incomplete_or_victory_mismatch")
    if not baseline or not metrics["seconds_per_round"]:
        reasons.append("missing_timing")
    elif metrics["seconds_per_round"] > 1.10 * baseline:
        reasons.append("time_regression")
    for name, threshold in (("navigation_replay_percent", 90), ("replay_success_percent", 98),
                            ("calls_per_round", 2), ("usd_per_round", .02)):
        value = metrics[name]
        if value is None or (not threshold <= value <= 100 if name.endswith("_percent") else value > threshold):
            reasons.append(name)
    return reasons


def report(records):
    """Return all batches, cohort-level aggregates and the current acceptance streak."""
    entries = [(r, r.get("job", r)) for r in records]
    entries.sort(key=lambda pair: datetime.fromisoformat(pair[1]["created"]))
    groups = defaultdict(list)
    reference = {}
    development = set()
    seen = set()
    batches = []
    streak = 0
    prior_stages = set()
    for record, job in entries:
        job_id = job["job_id"]
        if job_id in seen:
            raise ValueError(f"Duplicate job {job_id}")
        seen.add(job_id)
        stage = job.get("id")
        version = record.get("version")
        cohort = record.get("cohort")
        if cohort != "holdout":
            development.add((version, stage))
        groups[version, stage, cohort].append(job)
    for record, job in entries:
        stage, version, cohort = job.get("id"), record.get("version"), record.get("cohort")
        metrics = _metrics([job])
        baseline = record.get("baseline_seconds_per_round")
        if baseline is not None and (not math.isfinite(baseline) or baseline <= 0):
            raise ValueError("Expected a positive baseline")
        # Only the first successful version contributes to each stage's reference.
        if _complete(job) and job.get("seconds", 0) > 0:
            ref_version, seconds, rounds = reference.get(stage, (version, 0, 0))
            if ref_version == version:
                reference[stage] = (version, seconds + job["seconds"], rounds + job["done"])
            elif baseline is None:
                baseline = seconds / rounds
        reasons = _reasons(job, metrics, baseline)
        if not stage or not re.fullmatch(r"[0-9a-fA-F]{64}", version or "") or cohort not in ("cold", "warm", "holdout"):
            reasons.append("missing_experiment_labels")
        if cohort == "cold":
            reasons.append("cold_reference")
        if cohort == "holdout" and (version, stage) in development:
            reasons.append("holdout_overlap")
        if reasons or (batches and version != batches[-1]["version"]):
            streak = 0
        if not reasons:
            streak += 1
        # A held-out difficulty may already have supplied memory on an older build.
        # Absence from this ledger cannot establish that a stage is unseen.
        prior = stage in prior_stages
        prior_stages.add(stage)
        batches.append(dict(stage_seen_earlier=prior, job_id=job["job_id"], stage=stage, version=version, cohort=cohort,
                            result=job.get("result"), complete=_complete(job), seconds=job.get("seconds"),
                            baseline_seconds_per_round=baseline, reasons=reasons, **metrics))
    summaries = [dict(version=v, stage=s, cohort=c, failures=sum(not _complete(j) for j in jobs),
                      **_metrics(jobs)) for (v, s, c), jobs in groups.items()]
    accepted = streak >= 3 and {"holdout", "warm"} <= {b["cohort"] for b in batches[-3:]}
    return dict(accepted=accepted, streak=streak, groups=summaries, batches=batches)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    records = []
    for path in parser.parse_args().files:
        data = path.read_text(encoding="utf-8")
        if path.suffix == ".jsonl":
            records.extend(json.loads(line) for line in data.splitlines() if line.strip())
        else:
            contents = json.loads(data)
            if isinstance(contents, dict) and "records" in contents:
                contents = contents["records"]
            records.extend(contents if isinstance(contents, list) else [contents])
    print(json.dumps(report(records), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
