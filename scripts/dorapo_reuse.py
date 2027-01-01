from collections import Counter
from datetime import datetime
import re
from types import SimpleNamespace
from uuid import UUID

from drapo.policy import LABELS, decide
from drapo.tactics import Situation, choose
from portal.plays import MAX_PLAYS, safe_plays
from portal.selection import selections


def _scope(jobs):
    if any(type(j) is not dict or j.get("action") != "run" or type(j.get("count")) is not int
           or j["count"] != 1 for j in jobs):
        return "expected_single_runs"
    if type(jobs[0].get("id")) is not str or not jobs[0]["id"] or any(j.get("id") != jobs[0]["id"] for j in jobs):
        return "different_stage"
    version = jobs[0].get("worker_version")
    if type(version) is not str or not re.fullmatch("[a-f0-9]{64}", version) or any(
            j.get("worker_version") != version for j in jobs):
        return "unknown_or_mixed_worker"
    starts = [j.get("memory_start") for j in jobs]
    if any(m is not None for m in starts) and any(
            type(m) is not dict or type(m.get("hints")) is not bool or m["hints"] != starts[0]["hints"]
            or any(type(m.get(k)) is not str or not m[k] or m[k] != starts[0][k]
                   for k in ("game_version", "vision", "jev")) for m in starts):
        return "unknown_or_mixed_configuration"
    try:
        if len({UUID(j["job_id"]) for j in jobs}) != 3:
            return "duplicate_job"
        end = None
        for j in jobs:
            a, b = (datetime.fromisoformat(j[k]) for k in ("created", "updated"))
            if not a.tzinfo or not b.tzinfo or a > b or end and a < end:
                return "unknown_order"
            end = b
    except (TypeError, ValueError, KeyError, AttributeError):
        return "unknown_order"


def _assisted(job):
    if job.get("operator_checked") is True or "operatorReceipt" in job or job.get("operator") is True:
        return True
    return job.get("assisted") if type(job.get("assisted")) is bool else None


def _outcome(job, review, plays, assisted):
    if job.get("active") is not False:
        return "not_closed"
    if job.get("result") in ("stopped", "incomplete", "error"):
        return "failed"
    if assisted is True:
        return "assisted"
    if job.get("evidence_incomplete") or job.get("moreIncidents") is True:
        return "truncated"
    if (job.get("result") != "success" or job.get("phase") != "off" or job.get("outcome_unknown", False) is not False
            or not all(type(job.get(k)) is int for k in ("done", "sent", "verified", "victories"))
            or job["done"] != 1 or job["victories"] not in (0, 1) or not job["sent"] == job["verified"] > 0):
        return "unverified"
    if review and review(job):
        return "outcome_review"
    if type(plays) is str:
        return plays
    return "complete" if assisted is False else "assistance_unknown"


def _trace(job, kind):
    trace = job.get("reuse_trace")
    if job.get("reuse_truncated") is not False or type(trace) is not list or len(trace) > 128:
        return None
    for row in trace:
        if (type(row) is not dict or type(row.get("round")) is not int or row["round"] != 1
                or row.get("kind") not in ("model_verified", "replay_verified")
                or row.get("action") not in ("tap", "swipe", "back", "finish")
                or type(row.get("key")) is not str or not re.fullmatch("[a-f0-9]{32}", row["key"])):
            return None
    counts = Counter(row["key"] for row in trace)
    return {(r["key"], r["action"]): counts[r["key"]] for r in trace if r["kind"] == kind}


def _tap(job):
    rows = job.get("incidents")
    if job.get("moreIncidents") is not False or type(rows) is not list or len(rows) > 32:
        return None
    found = []
    for row in rows:
        if type(row) is not dict:
            return None
        if row.get("phase") != "selection":
            continue
        taps = selections(row.get("selections"))
        index = row.get("incident_id")
        if not taps or len(taps) != len(row["selections"]) or type(index) is not int or not 0 < index < 2**63:
            return None
        for tap in taps:
            if tap["target"] == "$difficulty":
                if tap["count"] != 1 or tap["frame"] < 1:
                    return None
                found.append(dict(incident_id=index, seq=tap["seq"], frame=tap["frame"],
                                  source=tap["source"], key=tap.get("source_key")))
    return found[0] if len(found) == 1 else None


def _verified_tap(job):
    tap = _tap(job)
    if not tap or not tap["key"] or tap["source"] not in ("model", "replay"):
        return None
    trace = _trace(job, tap["source"] + "_verified")
    return tap if trace and trace.get((tap["key"], "tap")) == 1 else None


def _teaching(first, later):
    prior, replay = _trace(first, "model_verified"), _trace(later, "replay_verified")
    if prior is None or replay is None:
        return dict(status="missing_or_truncated_trace")
    a, b = _tap(first), _tap(later)
    common = prior.keys() & replay.keys()
    matched = any(prior[key] == replay[key] == 1 for key in common)
    result = dict(first=a, revisit=b, trace_match=matched if matched or not common else None)
    if not b or not b["key"]:
        status = "selection_unverified"
    elif b["source"] == "rule":
        status = "rule_reference"
    elif b["source"] != "replay":
        status = "no_replay"
    elif replay.get((b["key"], "tap")) != 1:
        status = "trace_mismatch"
    elif a and a["source"] == "model" and a["key"] == b["key"]:
        status = "linked" if prior.get((a["key"], "tap")) == 1 else "trace_mismatch"
    else:
        status = "replay_only"
    return dict(result, status=status)


def _verified_plays(job):
    rows = job.get("plays")
    if job.get("plays_truncated") is not False or type(rows) is not list or not 0 < len(rows) <= MAX_PLAYS:
        return "missing_or_truncated_plays"
    plays = safe_plays(rows)
    if len(plays) != len(rows) or any(p["round"] != 1 or p["seq"] != i for i, p in enumerate(plays, 1)):
        return "invalid_play_order"
    if len(plays) != job.get("sent") or len(plays) != job.get("verified"):
        return "play_count_mismatch"
    if any(p["strategy"] == "recovery_agent" for p in plays):
        return "recovery_unverified"
    if any(p["outcome"] != "seen_on_field" for p in plays):
        return "play_unverified"
    return plays


def _play(plays):
    play = plays[0]
    if "team" not in play:
        return "missing_inputs"
    board = SimpleNamespace(enabled=play["enabled"], hand=tuple(map(LABELS.index, play["hand"])),
                            field=tuple(map(LABELS.index, play["field"])))
    if play["strategy"] == "policy":
        ranked = decide(board.field, board.hand, play["team"])
        pick = ranked[0]
        play["top_slots"] = [p["slot"] for p in ranked if p["score"] == pick["score"]]
        choices = {(pick["slot"], pick["rank"], "rank")}
    else:
        keys = ("skills", "protected", "cpu_only", "fusion_target")
        if not all(k in play for k in keys) or not set(play["protected"]) <= set(board.field):
            return "missing_inputs"
        args = {k: play[k] for k in keys}
        choices = set()
        for hp in ([play["low_hp"]] if "low_hp" in play else [False, True]):
            pick, reason, _ = choose(board, play["team"], Situation(**args, low_hp=hp))
            choices.add((pick["slot"], pick["rank"], reason))
    if len(choices) > 1:
        return "missing_inputs"
    if (play["slot"], play["rank"], play["reason"]) not in choices:
        return "choice_mismatch"
    return play


def _decision(first, third):
    a, b = _play(first), _play(third)
    if not isinstance(a, dict) or not isinstance(b, dict):
        return dict(status="unverified", first=a if type(a) is str else "verified",
                    third=b if type(b) is str else "verified")
    if a["strategy"] != b["strategy"] or a["team"] != b["team"] or a.get("cpu_only") != b.get("cpu_only"):
        return dict(status="different_strategy_or_team")
    same_slot, same_rank = a["slot"] == b["slot"], a["rank"] == b["rank"]
    context = {k: a[k] != b[k] if k in a and k in b else None
               for k in ("skills", "protected", "low_hp", "fusion_target")}
    tied = a["slot"] in b["top_slots"] if not same_slot and "top_slots" in b else None
    return dict(status="recomputed", strategy=a["strategy"], seq=[a["seq"], b["seq"]],
                slots=[a["slot"], b["slot"]], reasons=[a["reason"], b["reason"]],
                hand_changed=a["hand"] != b["hand"], field_changed=a["field"] != b["field"],
                context_changed=context, slot_changed=not same_slot, old_slot_tied=tied,
                old_slot_enabled=a["slot"] in b["enabled"], old_rank_present=a["rank"] in b["hand"],
                old_slot_same_rank=b["hand"][a["slot"]-1] == a["rank"], old_pick_selected=same_rank and same_slot,
                change="different_rank" if not same_rank else "unchanged" if same_slot else "same_rank_moved")


def compare_trials(first, second, third, *, outcome_review=None):
    jobs = first, second, third
    result = dict(scope="diagnostic_only")
    if error := _scope(jobs):
        return dict(result, error=error)
    played = [_verified_plays(j) for j in jobs]
    assisted = [_assisted(j) for j in jobs]
    outcomes = [_outcome(j, outcome_review, p, a) for j, p, a in zip(jobs, played, assisted)]
    usable = [status in ("complete", "assistance_unknown") for status in outcomes]
    taps = [_verified_tap(j) if ok else None for j, ok in zip(jobs, usable)]
    teaching, reuse_links = {}, {}
    for i, label in ((1, "second"), (2, "third")):
        current = taps[i]
        reuse_links[label] = [
            dict(trial=n, source=prior["source"]) for n, prior in enumerate(taps[:i], 1)
            if current and current["source"] == "replay" and prior and prior["key"] == current["key"]
        ]
        if usable[0] and usable[i]:
            teaching[label] = _teaching(first, jobs[i])
        else:
            teaching[label] = dict(status="run_unverified")
    decision = _decision(played[0], played[2]) if usable[0] and usable[2] else dict(status="run_unverified")
    return dict(result, outcomes=outcomes, assisted=assisted, configuration_known=first.get("memory_start") is not None,
                link_scope="same_transition_only", policy_source="current_code", teaching=teaching,
                reuse_links=reuse_links, decision=decision)
