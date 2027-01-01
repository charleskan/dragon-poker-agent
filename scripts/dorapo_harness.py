import asyncio
import fcntl
import json
import re
import sys
from base64 import b64decode
from contextlib import contextmanager
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4, uuid5

import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import StrictBool, StrictInt

server = FastMCP("Dorapo", log_level="WARNING")
endpoint = "https://drapo-web-481892049079.asia-northeast1.run.app/mcp/test"


token_path = Path.home() / ".config/dragon-poker-agent/test.token"
LOGIN_PROBES = frozenset(("identity protected ambiguous unknown calendar tap_wait repeat stale ack timeout "
                          "home bonus reward reward_ack ticket notice login_info keyboard transfer_title fields other_screen credentials "
                          "session spend account at_mark choice currency draw ocr_error calendar_mismatch").split())
LOGIN_CHECKS = frozenset(("header bonus_template day day_template gift tap_exact tap_crop at_single at_isolated "
                          "at_hud at_body crop_login crop_day crop_bonus crop_gift crop_match crop_risk "
                          "at_word at_day at_gift at_tap at_template at_other at_flat calendar_match at_name "
                          "at_icon role_match at_fixed at_complete at_contact at_row_contact at_region_mark "
                          "at_region_contact at_region_complete at_bounded at_region_bounded at_aligned "
                          "at_separated at_region_clear at_full_missing at_full_near at_full_separated "
                          "at_region_separated at_region_isolated at_region_missing at_region_near "
                          "at_role_field at_stat_field at_stat_read at_hud_reference at_hud_match "
                          "at_upper at_profile at_gauge at_balance at_cross_field gauge_match gauge_stp "
                          "tap_seen tap_pair tap_frame_expired tap_gap_expired tap_pair_over_8s "
                          "claim_panel claim_title claim_exact claim_reference gift_notice "
                          "info_layout info_content info_control info_outside").split())
TRANSFER_CHECKS = frozenset(("panel red rim wings glyphs text external crossing control strong digit center "
                             "fragment words crop1 crop2 pair fresh wing_far band_single band_ok band_center "
                             "band_covers frame_single frame_button frame_covers frame_ok frame_bracket "
                             "frame_case frame_extra frame_ascii frame_japanese band_inside button_single "
                             "button_ok button_inside button_center button_covers frame_conflict crop_conflict "
                             "wing_outside wing_detached glyph_pair frame_marks frame_letters frame_numeric_or_jp "
                             "frame_danger crop_marks crop_letters crop_numeric_or_jp crop_danger "
                             "frame_rim frame_pair frame_print frame_control frame_opposed frame_ordered_ok "
                             "frame_other_letter frame_other_text frame_other_symbol frame_layout "
                             "frame_single_word frame_affix_p frame_affix_s frame_affix_other "
                             "heading_body_exact heading_body_confident heading_body_position heading_extra_inside "
                             "tail_single tail_rim tail_below tail_blank panel_match tail_control tail_submit "
                             "tail_digit tail_symbol tail_digit_outside tail_clear frame_center_conflict reference_match "
                             "background_border background_risk background_join").split())
TRANSFER_PROBES = frozenset((
    "keyboard", "fields", "ocr_timeout", "ocr_error", "no_completion", "duplicate_completion", "isolated_at",
    "isolated_question", "danger", "denied", "confirm", "negative", "button_count", "button_shape", "phrase_position",
    "other_ok", "row_conflict", "inside_weak", "inside_weak_non_ok", "inside_weak_pair", "inside_weak_mismatch",
    "crop_non_ok", "pair_mismatch", "row_external", "row_multiple", "row_strong", "row_digit", "row_control",
    "row_text", "crop_disagree", "panel_missing", "panel_crossing", "panel_control", "panel_text", "panel_wing",
    "button_conflict", "button_text", "background_conflict", "panel_mismatch", "band_conflict", "button_read",
))
RESULT_KEYS = ("result_replays loss_menu_learned loss_menu_replayed win_menu_learned win_menu_replayed "
               "neutral_next_sent neutral_next_returned neutral_tap_learned neutral_tap_replayed "
               "tier_no_source tier_mismatch tier_stale tier_sent tier_reject_precondition tier_reject_deadline "
               "tier_reject_role tier_reject_badges tier_reject_focus tier_reject_body tier_reject_auth "
               "tier_reject_error tier_stable_list tier_stable_preview tier_table_match ")
DEFER_KEYS = ("black_waits black_expiries entry_waits entry_hands entry_resumed entry_expiries "
              "entry_extended entry_extended_hands entry_extended_resumed entry_extended_expiries "
              "deal_reset deal_sent deal_verified "
              "transition_deferred transition_settled transition_expired "
              "nav_strokes_deferred nav_mixed_strokes_deferred "
              "nav_next_gap nav_next_guard nav_next_menu nav_next_point nav_next_rechecked "
              "nav_next_identity nav_next_hud nav_next_changed nav_return_deferred nav_return_expired "
              "load_rotations load_recorded_ms load_resume_ms first_verified_ms last_verified_ms "
              "neutral_review_ms return_confirmed_ms "
              "live_prepares live_check_ms live_auth_ms live_frames live_frame_ms live_hand_expired "
              "hud_waits hud_hands hud_resumed hud_expiries same_hand_blocked nav_weak_marker_no_hand nav_strong_marker_no_hand nav_window_rejected "
              "nav_menu_wait_window nav_menu_wait_motion nav_menu_wait_identity nav_menu_wait_header nav_menu_reject nav_menu_reject_changed "
              "nav_menu_reject_expired nav_menu_reject_target nav_discard_board_done nav_discard_board_pending nav_discard_marker_done nav_discard_marker_pending "
              "nav_discard_reconnect_done nav_discard_reconnect_pending nav_live_tap_rejected nav_menu_confirmed nav_menu_motion_confirmed")


@contextmanager
def exclusive():
    with (token_path.parent / "dorapo-stp.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def request(name, **params):
    if name in ("start_test_run", "retry_test_run", "scan_test_events", "retry_test_scan", "sync_test_role",
                "resolve_interrupted_test_run", "retry_test_transfer", "verify_test_home", "resume_test_login",
                "return_test_results"):
        try:
            with exclusive():
                return _request(name, **params)
        except BlockingIOError:
            return {"error": "operator_busy"}
        except OSError:
            return {"error": "unavailable"}
    return _request(name, **params)


def _request(name, *, token=None, **params):
    try:
        if token is None:
            token = token_path.read_text().strip()
        response = httpx.post(endpoint, timeout=45, trust_env=False, follow_redirects=False,
                              headers={"Authorization": "Bearer " + token,
                                       "Accept": "application/json, text/event-stream"},
                              json=dict(jsonrpc="2.0", id=str(uuid4()), method="tools/call",
                                        params=dict(name=name, arguments=params)))
        if response.status_code != 200:
            return {"error": "http", "status": response.status_code}
        result = response.json().get("result", {})
        if result.get("isError") or "content" not in result:
            return {"error": "request_rejected", "tool": name}
        item = result["content"][0]
        if name == "get_job_screenshot" and item.get("type") == "image":
            return {"jpeg": b64decode(item["data"], validate=True)}
        value = json.loads(item["text"])
        return value if isinstance(value, dict) else {"error": "invalid_result"}
    except (OSError, httpx.HTTPError, ValueError, IndexError, KeyError, TypeError):
        return {"error": "unavailable", "tool": name}


def fields(data, keys):
    return {k: data[k] for k in keys.split() if k in data and
            (data[k] is None or type(data[k]) in (bool, int, float) or
             isinstance(data[k], str) and len(data[k]) <= 80)}


def bounded(data, optional=()):
    removable = iter(optional)
    while len(json.dumps(data, ensure_ascii=False).encode()) > 4096:
        key = next((k for k in removable if k in data), None)
        if key is None:
            return {"error": "summary_too_large"}
        data.pop(key)
        data["details_truncated"] = True
    return data


def _jev(row):
    keys = ("jev_calls", "jev_unpriced", "jev_nano_usd")
    if (all(type(row.get(k)) is int and 0 <= row[k] < 2**53 for k in keys)
            and row["jev_unpriced"] <= row["jev_calls"] < 2**31
            and (row["jev_calls"] > row["jev_unpriced"] or row["jev_nano_usd"] == 0)):
        return {k: row[k] for k in keys}
    return {}


def _partial_cost(row):
    known = row.pop("micro_usd", None)
    for key in ("usd_per_win", "navigation_micro_usd", "wait_micro_usd", "outcome_micro_usd"):
        row.pop(key, None)
    if type(known) is int and known >= 0:
        row["known_micro_usd"] = known


def job(data):
    summary = fields(data, "error status job_id action active result phase count done victories outcome_unknown sent verified worker_version seconds micro_usd usd_per_win scanPartial scanStage scanTimeout activityCount tierCount runnableTierCount")
    if data.get("action") == "run":
        summary.update(fields(data, "id"))
        if (data.get("active") is False and type(data.get("count")) is int
                and data["count"] == 1 and data.get("seek_shortage") is True):
            summary["seek_shortage"] = True
    elif data.get("action") == "sync":
        if "resultFrom" in data:
            project_path()
            from drapo.trial import RETURN_STATES
            try:
                source = UUID(data["resultFrom"])
                target = UUID(data["job_id"])
                after = UUID(data["returnAfter"]) if "returnAfter" in data else None
            except (KeyError, TypeError, ValueError, AttributeError):
                return {"error": "invalid_result"}
            if (str(source) != data["resultFrom"] or str(target) != data["job_id"] or source == target
                    or after is not None and (str(after) != data["returnAfter"] or after in (source, target))
                    or {"home_only", "resume_login", "transfer_ack", "transfer_check_reason"}.intersection(data)):
                return {"error": "invalid_result"}
            summary["resultFrom"] = str(source)
            if after is not None:
                summary["returnAfter"] = str(after)
            if (data.get("active") is False and data.get("phase") == "off"
                    and data.get("returnClaim") in ("claimed", "unclaimed")):
                summary["returnClaim"] = data["returnClaim"]
            state = data.get("returnState")
            if type(state) is str and state in RETURN_STATES:
                summary["returnState"] = state
        if data.get("home_only") is True and "resume_login" not in data:
            summary["home_only"] = True
        if data.get("resume_login") is True and "home_only" not in data:
            summary["resume_login"] = True
            if data.get("calendar_checked") is True:
                summary["calendar_checked"] = True
            probe = data.get("login_probe")
            if type(probe) is str and probe in LOGIN_PROBES:
                summary["login_probe"] = probe
                checks = data.get("login_checks")
                if (type(checks) is dict and checks and checks.keys() <= LOGIN_CHECKS
                        and all(type(value) is bool for value in checks.values())):
                    summary["login_checks"] = checks
    if data.get("evidence_incomplete") is True:
        summary["evidence_incomplete"] = True
        _partial_cost(summary)
    return summary


def project_path():
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.append(root)


def stp_tools():
    project_path()
    from scripts import dorapo_stp
    return dorapo_stp


def observed_stamina(data, prior):
    try:
        last = data["incidents"][0]
        if (data.get("active") is not False or not last["has_image"]
                or last["phase"] not in ("results", "menu", "events") and not stp_tools().is_return_menu(data)
                or last["created"] <= (prior.get("observed_at") or "")):
            return prior
        ref = request("get_job_screenshot", job_id=data["job_id"], incident_id=last["incident_id"])
        reader = stp_tools()
        values = reader.observed_balance(reader.decode(ref["jpeg"]))
        if not values:
            return prior
        return dict(value=values["stp"], maximum=values["maximum"], stones=values["stones"],
                    observed_at=last["created"], incident_id=last["incident_id"], phase=last["phase"])
    except Exception:
        return prior


def recent_refills(scope, recent):
    from datetime import datetime

    if not scope.get("sync_role"):
        return []
    stages = {r["id"]: r for r in scope.get("stages", [])}
    runs = {r["job_id"]: r for r in recent[:10] if r.get("action") == "run" and r.get("active") is False
            and re.fullmatch(r"[a-f0-9-]{36}", r.get("job_id", ""))}
    records = []
    for source, run in runs.items():
        root = token_path.parent
        for path in (root / f"stp-{source}.json", *root.glob(f"stp-operator-{source}-*.json")):
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
                    continue
                state = json.loads(path.read_text())
                stage = stages[state["stage"]]
                operator = path.name.startswith("stp-operator-")
                if operator:
                    if state.get("source") != source or state.get("level") != stage["level"]:
                        continue
                elif run["id"] != state["stage"] or runs[state["job_id"]]["id"] != state["stage"]:
                    continue
                if (state.get("task") or state.get("uncertain") or state["cost"] != stage["stp"]
                        or not stp_tools().refilled(state, state["after"])):
                    continue
                before, after = state["before"], state["after"]
                item = dict(origin="operator" if operator else "worker_handoff", method=state["sent"][-1],
                            stage_id=stage["id"], stp_before=before["stp"], stp_after=after["stp"],
                            stone_delta=after["stones"] - before["stones"])
                if item["stone_delta"] != -int(item["method"] == "stone"):
                    continue
                if not operator and ("pre_departure" in state or "refill_done_from" in state):
                    if not stp_tools().valid_pre_departure(state, source):
                        continue
                    resumed = runs[state["job_id"]]
                    returned = (state["job_id"] != source and run.get("count") == resumed.get("count") == 1
                                and run.get("result") == "incomplete" and resumed.get("result") == "success"
                                and resumed.get("done") == 1 and state.get("entry") == "returned")
                    debit = state["pre_departure"]["stp"] - after["stp"]
                    charge = state.get("charge") if returned else "unknown"
                    if not (charge == "compatible" and 0 < debit <= state["cost"]
                            or charge == "no_debit_observed" and debit == 0):
                        charge = "unknown"
                    item.update(refill_observed=True, stp_pre_departure=state["pre_departure"]["stp"],
                                entry="returned" if returned else "unknown",
                                charge=charge)
                if not operator and state.get("after_source") in ("retained_menu", "live_original"):
                    observed = datetime.fromisoformat(state["observed_at"])
                    if observed.tzinfo:
                        item.update(after_source=state["after_source"], observed_at=observed.isoformat())
                records.append(dict(item, **fields(state, "tickets_before tickets_after")))
                if len(records) == 3:
                    return records
            except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, ImportError):
                continue
    return records


@server.tool(description="Start here. Grant, build, blockers, jobs and costs. last_stamina is historical. recent_refills separates operator receipts from worker handoffs. Set live=true to read current STP, stones and tiers on the idle original phone.")
def dorapo_status(live: StrictBool = False) -> dict:
    scope = request("get_test_scope")
    if "error" in scope:
        return fields(scope, "error status")
    status = request("get_test_diagnostics")
    stamina = fields(status.get("last_stamina", {}), "value observed_at before_battle")
    rows = []
    for item in status.get("recent", [])[:3]:
        frames = [n for n in item.get("replay_ids", []) if type(n) is int][:4]
        rows.append(dict(job(item), replay_ids=frames))
    if not live and scope.get("sync_role"):
        for row in rows:
            if row.get("active") is False and row.get("job_id"):
                stamina = observed_stamina(request("get_job_log", job_id=row["job_id"]), stamina)
                if stamina.get("incident_id"):
                    break
    extra = {}
    refills = recent_refills(scope, status.get("recent", []))
    if refills:
        extra["recent_refills"] = refills
    if live:
        try:
            with exclusive():
                extra["live"] = stp_tools().live_view(_request, token_path.parent, scope, rows[0] if rows else None)
        except BlockingIOError:
            extra["live"] = {"error": "operator_busy"}
        except Exception:
            extra["live"] = {"error": "live_unavailable"}
    return bounded(dict(extra, **fields(scope, "expires rounds all_stages scan_events sync_role automatic_pool original_device_available"),
                        stage_count=len(scope.get("stages", [])), recent=rows, **({"last_stamina": stamina} if stamina else {}),
                        coverage=fields(status.get("coverage", {}), "titles titles_without_tiers listed_without_tiers tiers reported_tiers unreviewed_tiers partial_titles exploring reached_home cached_pages empty_pages"),
                        master=fields(status.get("master", {}), "state gameVersion versionCode updateRequired"),
                        diagnostics=fields(status, "error status web_code_version"),
                        blockers=[s for s in status.get("blockers", []) if s in {
                            "master_update_required", "dispatch_consent_changed", "account_busy",
                            "original_device_unavailable", "order_pending", "order_review", "management_paused"}]),
                   ("recent_refills", "recent", "coverage") if live else ("recent_refills",))


@server.tool(description="Summarize closed runs and scans in the grant, optionally only its latest tagged worker. First means round one of the first granted job for a stage ID. Known costs include failed jobs. Setup is separate from round counts.")
def dorapo_evidence(latest_worker: bool = False) -> dict:
    data = request("get_test_diagnostics", evidence="latest" if latest_worker else "grant")
    report = data.get("evidence")
    if not isinstance(report, dict):
        return fields(data, "error status") or {"error": "no_evidence"}
    summary = fields(report, "scope selected_worker active since through worker_count")
    for key in ("special", "ordinary", "unclassified", "scans"):
        if key not in report:
            continue
        group = report[key]
        detail = fields(group, "jobs successful_jobs unknown_jobs missing_worker incomplete_cost_jobs known_micro_usd unpriced calls "
                        "partial timeouts complete victories missing_wins setup_micro_usd first_stage_ids "
                        "missing_first_round usd_per_win")
        detail.update(_jev(group))
        for cohort in ("first", "later"):
            if cohort in group:
                detail[cohort] = fields(group[cohort], "rows incomplete_cost_rows known_micro_usd navigation nav_replays "
                                        "replayed replay_success transfer_replays transfer_success "
                                        "same_event_replays same_event_success")
                detail[cohort].update(_jev(group[cohort]))
        summary[key] = detail
    return bounded(summary)


def _outcome_review(data):
    if data.get("action") != "run" or not all(data.get(k) == 1 for k in ("count", "done", "victories")):
        return
    defeats, wins = [], []
    partial = data.get("moreIncidents") is True
    for row in data.get("incidents", []):
        if row.get("phase") == "loss_return":
            return
        if row.get("phase") != "results":
            continue
        decisions = row.get("decisions", [])
        partial |= len(decisions) >= 50 or (row.get("attempts") or 0) > sum(d.get("called") is True for d in decisions)
        for index, d in enumerate(decisions):
            if d.get("outcome") != "proposed":
                continue
            if d.get("action") == "defeat" and d.get("called") is True and d.get("model") not in (None, "", "local"):
                bucket = defeats
            elif (d.get("action") == "victory" and d.get("model") == "local"
                  and d.get("called") is False and d.get("reason") == "memory_hit"):
                bucket = wins
            else:
                continue
            ids = [n for n in d.get("frame_ids", [])[:5] if type(n) is int and 0 <= n < 2**53]
            ref = dict(incident_id=row.get("incident_id"), frame_ids=ids)
            bucket.append((d.get("timestamp"), index, ref))
    uncertain = None
    for start, i, defeat in defeats:
        for end, j, victory in wins:
            if defeat["incident_id"] is not None and defeat["incident_id"] == victory["incident_id"]:
                before = i < j
            elif start and end and start != end:
                before = start < end
            else:
                uncertain = dict(reason="unknown_order", defeat=defeat, victory=victory)
                continue
            if before:
                return dict(reason="truncated" if partial else "conflicting_proposals", defeat=defeat, victory=victory)
    if uncertain:
        return uncertain
    if partial and defeats:
        return dict(reason="truncated", defeat=defeats[0][2])


def _cost_outcome(data, reviews, *, terminal=False):
    status, done, wins = data.get("result"), data.get("done"), data.get("victories")
    failed = status in ("stopped", "incomplete", "error")
    if terminal and failed and type(done) is int and done in (0, 1):
        return False
    if review := _outcome_review(data):
        reviews[data["job_id"]] = review
    elif data.get("outcome_unknown", False) is False and type(done) is int and done in (0, 1):
        if status == "success" and done == 1 and type(wins) is int and wins in (0, 1):
            return True
        if failed:
            return False


def _priced(rows, usage):
    if not isinstance(rows, dict) or not rows or not isinstance(usage, dict):
        return False
    billed = usage.get("micro_usd")
    for row in rows.values():
        if not isinstance(row, dict) or not row or row.get("unpriced"):
            return False
        price = row.get("micro_usd", 0)
        if type(price) is not int or price < 0 or (
            (price or any(row.get(k) for k in ("calls", "navigation", "wait", "outcome")))
            and (row.get("unpriced") != 0 or "micro_usd" not in row)
        ):
            return False
    return type(billed) is int and billed >= 0 and billed == sum(row.get("micro_usd", 0) for row in rows.values())


def _ceiling(first, cost, outcome):
    if outcome is None:
        return None
    if not outcome:
        return 0
    if not first:
        return 50 if cost == 0 else 0
    return 50 * max(0, first - cost) / first


@server.tool(description="Cost ceiling only, never acceptance. Supply three chronological single-round same-stage job groups, including retries and handoffs, and all setup scan IDs including failures. Charges full setup to these three trials.")
def dorapo_cost_bound(trials: list[list[UUID]], scans: list[UUID]) -> dict:
    if len(trials) != 3 or not all(trials):
        return {"error": "three_trials_required"}
    ids = scans + [key for group in trials for key in group]
    if len(set(ids)) != len(ids):
        return {"error": "duplicate_job"}
    version = stage = end = None
    groups = []
    reviews = {}
    outcomes = []
    for index, group in enumerate([scans, *trials]):
        costs = dict(micro_usd=0, navigation_micro_usd=0, wait_micro_usd=0, outcome_micro_usd=0)
        for key in group:
            data = request("get_job_log", job_id=str(key))
            if data.get("job_id") != str(key) or data.get("active") is not False:
                return {"error": "job_unavailable_or_active", "job_id": str(key)}
            if data.get("evidence_incomplete") is True:
                return {"error": "unknown_cost", "job_id": str(key)}
            if not data.get("created") or not data.get("updated") or end and data["created"] < end:
                return {"error": "unknown_or_overlapping_times"}
            end = data["updated"]
            version = version or data.get("worker_version")
            if not version or version != data.get("worker_version"):
                return {"error": "unknown_or_mixed_worker"}
            if not index:
                if data.get("action") != "events":
                    return {"error": "expected_scan"}
            else:
                stage = stage or data.get("id")
                if not stage or data.get("id") != stage or data.get("action") != "run" or data.get("count") != 1:
                    return {"error": "expected_same_stage_single_round"}
                if key == group[-1]:
                    outcomes.append(_cost_outcome(data, reviews))
                elif data.get("done") != 0:
                    return {"error": "extra_round"}
            rows = data.get("usage") or {}
            usage = data.get("usage_total") or {}
            if not _priced(rows, usage):
                return {"error": "unknown_cost", "job_id": str(key)}
            for name, total in costs.items():
                value = usage.get(name)
                category = name.removesuffix("_micro_usd")
                missing = any(row.get(category) and name not in row for row in rows.values())
                costs[name] = total + value if not missing and total is not None and type(value) is int and value >= 0 else None
        groups.append(costs)
    setup, first, second, third = (g["micro_usd"] for g in groups)
    result = dict(worker_version=version, stage_id=stage, scope="supplied_jobs_only", scans=groups[0],
                  trials=groups[1:], total_micro_usd=setup + first + second + third, setup_split=3)
    baseline = first * 3 + setup
    if baseline and outcomes[0]:
        result["savings_fraction"] = 3 * (2 * first - second - third) / (2 * baseline)
    if reviews:
        result.update(outcome_review=reviews, unavailable="outcome_review")
    elif not outcomes[0] or None in outcomes:
        result["unavailable"] = "incomplete_trial"
    if not outcomes[0]:
        return result
    bounds = [_ceiling(baseline, 3 * cost + setup, outcome)
              for outcome, cost in zip(outcomes[1:], (second, third))]
    result["per_revisit_upper_bounds"] = bounds
    if None not in bounds:
        result["score_upper_bound"] = sum(bounds) / 2
    return result


def _exact(cost):
    return int(cost) if cost.denominator == 1 else str(cost)


def _bill(data):
    rows = data.get("usage")
    total = data.get("usage_total")
    total = total if type(total) is dict else {}
    parts = [row for row in rows.values() if type(row) is dict] if type(rows) is dict else []
    amounts = [row.get("micro_usd") for row in parts]
    known = sum(n for n in amounts if type(n) is int and n >= 0)
    billed = total.get("micro_usd")
    if type(billed) is int and billed >= 0:
        known = min(known, billed) if parts else billed
    closed = data.get("evidence_incomplete") is not True
    complete = closed and _priced(rows, total) and total.get("unpriced", 0) == 0
    meter = _jev(total) if closed else {}
    return known, complete, meter


@server.tool(description="Conditional cost ceilings only. Supply up to ten groups of three trials, with run IDs including retries in order. Each scan is [job ID, predeclared beneficiary trial indices] using zero-based flattened trial order. Include failures. Costs in micro-USD use exact n/d strings for fractions. Registration, autonomy and reuse are not verified.")
def dorapo_batch_cost(groups: list[list[list[UUID]]], scans: list[tuple[UUID, list[StrictInt]]]) -> dict:
    if not 1 <= len(groups) <= 10 or any(len(group) != 3 or not all(group) for group in groups):
        return {"error": "three_trials_per_group_required"}
    trials = [trial for group in groups for trial in group]
    setup = [key for key, _ in scans]
    ids = setup + [key for trial in trials for key in trial]
    if len(set(ids)) != len(ids):
        return {"error": "duplicate_job"}
    for _, targets in scans:
        if (not targets or any(type(i) is not int or not 0 <= i < len(trials) for i in targets)
                or len(set(targets)) != len(targets)):
            return {"error": "invalid_beneficiaries"}
    logs, times, prices, unknown, versions = {}, {}, {}, set(), set()
    jev = dict(known_nano_usd=0, unpriced_calls=0, missing_jobs=0)
    for key in ids:
        data = request("get_job_log", job_id=str(key), metadata_only=True)
        if data.get("job_id") != str(key) or data.get("active") is not False:
            return {"error": "job_unavailable_or_active", "job_id": str(key)}
        try:
            created, updated = (datetime.fromisoformat(data[k]) for k in ("created", "updated"))
            if not created.tzinfo or not updated.tzinfo or created > updated:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            return {"error": "unknown_or_overlapping_times"}
        times[key] = created, updated
        logs[key] = data
        version = data.get("worker_version")
        versions.add(version if type(version) is str and re.fullmatch("[0-9a-f]{64}", version) else None)
        prices[key], complete, meter = _bill(data)
        if not complete:
            unknown.add(key)
        jev["known_nano_usd"] += meter.get("jev_nano_usd", 0)
        jev["unpriced_calls"] += meter.get("jev_unpriced", 0)
        jev["missing_jobs"] += int(not meter)
    intervals = sorted(times.values())
    if any(a[1] > b[0] for a, b in zip(intervals, intervals[1:])):
        return {"error": "unknown_or_overlapping_times"}
    totals = [Fraction(sum(prices[k] for k in trial)) for trial in trials]
    direct = [int(cost) for cost in totals]
    priced = [not unknown.intersection(trial) for trial in trials]
    for key, targets in scans:
        if logs[key].get("action") != "events":
            return {"error": "expected_scan"}
        for i in targets:
            if times[key][1] > times[trials[i][-1]][0]:
                return {"error": "late_scan"}
            totals[i] += Fraction(prices[key], len(targets))
            priced[i] &= key not in unknown
    version = next(iter(versions)) if len(versions) == 1 else None
    result = dict(scope="conditional_supplied_jobs", worker_version=version, known_micro_usd=sum(prices.values()),
                  known_scan_micro_usd=sum(prices[k] for k in setup), unknown_jobs=len(unknown), jev=jev,
                  groups=[], pairs=0)
    base = later = Fraction()
    ceilings = []
    review = {}
    comparable = bool(version)
    prices_known = True
    for n, group in enumerate(groups):
        stage = logs[group[0][0]].get("id")
        end = None
        outcomes = []
        for trial in group:
            for key in trial:
                data = logs[key]
                if (not stage or data.get("id") != stage or data.get("action") != "run"
                        or type(data.get("count")) is not int or data["count"] != 1):
                    return {"error": "expected_same_stage_single_round"}
                if end and times[key][0] < end:
                    return {"error": "unknown_or_overlapping_times"}
                end = times[key][1]
                if key != trial[-1] and (type(data.get("done")) is not int or data["done"] != 0):
                    return {"error": "extra_round"}
            outcomes.append(_cost_outcome(data, review, terminal=True))
        span = slice(3*n, 3*n+3)
        costs, valid = totals[span], priced[span]
        detail = dict(run_known_micro_usd=direct[span], known_micro_usd=list(map(_exact, costs)),
                      priced=valid, outcomes=outcomes)
        result["groups"].append(detail)
        if not outcomes[0]:
            comparable &= outcomes[0] is False
            continue
        result["pairs"] += 2
        base += 2 * costs[0]
        later += costs[1] + costs[2]
        comparable &= None not in outcomes
        prices_known &= all(valid)
        bounds = [_ceiling(costs[0], costs[i], outcomes[i])
                  if version and (outcomes[i] is False or valid[0] and valid[i]) else None
                  for i in (1, 2)]
        detail["upper_bounds"] = [float(v) if v is not None else None for v in bounds]
        ceilings.extend(bounds)
    if comparable and result["pairs"]:
        if prices_known:
            result.update(paired_baseline_micro_usd=_exact(base), paired_revisit_micro_usd=_exact(later))
            if base:
                result["savings_fraction"] = float(1 - later / base)
        if None not in ceilings:
            result["score_upper_bound"] = float(sum(ceilings) / len(ceilings))
    return bounded(result)


@server.tool(description="Review the last ten authorized jobs across stages and builds, three per page. Scan coverage may be partial.")
def dorapo_progress(page: int = 0) -> dict:
    history = request("get_test_diagnostics")
    if "error" in history:
        return fields(history, "error status")
    scope = request("get_test_scope")
    stages = {row["id"]: row for row in scope.get("stages", [])}
    start = max(0, page) * 3
    recent = history.get("recent", [])
    rows = []
    for item in recent[start:start + 3]:
        row = job(item)
        if item.get("action") == "run":
            row.update(fields(stages.get(item.get("id"), {}), "title level"))
            row["first_round"] = fields(item.get("first_round", {}),
                                        "navigation nav_replays transfer_replays transfer_success same_event_replays "
                                        "same_event_success micro_usd navigation_micro_usd unpriced " + DEFER_KEYS)
            if row.get("evidence_incomplete"):
                _partial_cost(row["first_round"])
        else:
            row.pop("id", None)
            row.pop("count", None)
        rows.append(row)
    return bounded(dict(page=page, available=len(recent), jobs=rows))


@server.tool(description="List up to eight authorized stages and stamina costs. previous_job means a closed run with this ID under this grant, including failures.")
def dorapo_stages(page: int = 0) -> dict:
    scope = request("get_test_scope")
    if "error" in scope:
        return fields(scope, "error status")
    start = max(0, page) * 8
    stages = scope.get("stages", [])
    return bounded(dict(rounds=scope.get("rounds"), total=len(stages),
                        stages=[fields(s, "id title level stp expired unlock previous_job") for s in stages[start:start+8]]))


def launch(stage_id, nonce, rounds, auto_recover, *, video_probe=False, seek_shortage=False, live_video=False,
           tier_revisit=False):
    options = {} if rounds is None else {"rounds": rounds}
    if video_probe:
        options["video_probe"] = True
    if seek_shortage:
        options["seek_shortage"] = True
    if live_video:
        options["live_video"] = True
    if tier_revisit:
        options["tier_revisit"] = True
    intent = dict(stage_id=stage_id, nonce=str(nonce), **options)
    path = token_path.parent / f"start-{nonce}.json"
    try:
        with exclusive():
            binding = dict(intent, auto_recover=auto_recover)
            if path.exists():
                if binding != json.loads(path.read_text()):
                    return {"error": "nonce_options_changed"}
            else:
                with path.open("x") as output:
                    json.dump(binding, output)
            return job(_request("start_test_run", **intent))
    except BlockingIOError:
        return {"error": "operator_busy"}
    except (OSError, ValueError):
        return {"error": "unavailable"}


@server.tool(description="Launch a paid live batch. For one authorized free or single-ticket STP refill, start with rounds=1, auto_recover=true and seek_shortage=false. This waits until battle or a stop. Use seek_shortage=true only if the original phone is already at the exact stage preview or departure lobby and the unique non-star level starts with the event title. Recruitment selection requires room creation in the same run. With rounds=1 and auto_recover=false choose one of video_probe for passive stream measurement, live_video to play via stream, or tier_revisit to re-open the same difficulty list after an inconclusive result on the original phone. The counter observation does not change the score. Repeat identical options and nonce on timeout.")
async def dorapo_start(stage_id: str, nonce: UUID, rounds: StrictInt | None = None, auto_recover: StrictBool = False,
                       video_probe: StrictBool = False, seek_shortage: StrictBool = False, live_video: StrictBool = False,
                       tier_revisit: StrictBool = False) -> dict:
    if type(tier_revisit) is not bool or (tier_revisit and (
            type(rounds) is not int or rounds != 1 or auto_recover is not False
            or video_probe is not False or seek_shortage is not False or live_video is not False)):
        return {"error": "invalid_tier_revisit"}
    if type(live_video) is not bool or (live_video and (
            type(rounds) is not int or rounds != 1 or auto_recover is not False
            or video_probe is not False or seek_shortage is not False)):
        return {"error": "invalid_live_video"}
    if type(seek_shortage) is not bool or (seek_shortage and (
            type(rounds) is not int or rounds != 1 or auto_recover is not True or video_probe is not False)):
        return {"error": "invalid_seek_shortage"}
    if type(video_probe) is not bool or (video_probe and (
            type(rounds) is not int or rounds != 1 or auto_recover is not False)):
        return {"error": "invalid_video_probe"}
    if auto_recover and rounds != 1:
        return {"error": "recovery_requires_one_round"}
    options = {"video_probe": True} if video_probe else {}
    if seek_shortage:
        options["seek_shortage"] = True
    if live_video:
        options["live_video"] = True
    if tier_revisit:
        options["tier_revisit"] = True
    run = await asyncio.to_thread(launch, stage_id, nonce, rounds, auto_recover, **options)
    result = dict(run, nonce=str(nonce))
    if not auto_recover or "job_id" not in run:
        return bounded(result)
    for poll in range(60):
        if run.get("active") is False:
            if seek_shortage and not poll and run.get("result") == "incomplete":
                current = await asyncio.to_thread(request, "get_job_log", job_id=run["job_id"])
                if current.get("job_id") != run["job_id"] or current.get("active") is not False:
                    return bounded(dict(result, error="shortage_mode_unconfirmed"))
                run = job(current)
                result = dict(run, nonce=str(nonce))
            if run.get("result") == "incomplete" and not run.get("victories") and not run.get("outcome_unknown"):
                if seek_shortage and (run.get("seek_shortage") is not True or run.get("id") != stage_id):
                    return bounded(dict(result, error="shortage_mode_unconfirmed"))
                receipt = await asyncio.to_thread(_recover_stp, UUID(run["job_id"]), uuid5(nonce, "stp"), True,
                                                  require_seek=seek_shortage)
                result["recovery"] = receipt
                if receipt.get("job_id"):
                    result = dict(job(await asyncio.to_thread(request, "get_job_log", job_id=receipt["job_id"])),
                                  nonce=str(nonce), recovery=receipt)
            break
        if run.get("phase") == "battle" or run.get("victories"):
            break
        await asyncio.sleep(5)
        current = await asyncio.to_thread(request, "get_job_log", job_id=run["job_id"])
        if current.get("job_id") == run["job_id"]:
            run = job(current)
            result.update(run)
    return bounded(result)


def _recover_stp(job_id, nonce, use_stone, *, require_seek=False, resume_from=None):
    try:
        with exclusive():
            options = {"require_seek": True} if require_seek else {}
            if resume_from is not None:
                options["resume_from"] = str(resume_from)
            return bounded(stp_tools().recover(_request, token_path.parent, str(job_id), str(nonce), use_stone, **options))
    except BlockingIOError:
        return {"error": "operator_busy"}
    except OSError:
        return {"error": "unavailable"}


@server.tool(description="Inspect or recover STP after a failed single run on the original phone. The legacy use_stone=true enables one free or single-ticket refill and resume. Retry with the same nonce. To resume once after a verified pre-input handoff failure, pass the original shortage job and nonce, resume_from=failed worker job and use_stone=false. No stone spending, purchases or revivals.")
def dorapo_recover_stp(job_id: UUID, nonce: UUID, use_stone: StrictBool = False, resume_from: UUID | None = None) -> dict:
    return _recover_stp(job_id, nonce, use_stone, resume_from=resume_from)


@server.tool(description="Scan live events on the granted account. May incur rental and AI costs. Retry with the same nonce.")
def dorapo_scan(nonce: UUID) -> dict:
    return dict(job(request("scan_test_events", nonce=str(nonce))), nonce=str(nonce))


@server.tool(description="Resume automatic management for the granted role and retry its last navigation timeout on the same idle phone and stage. One paid round. Reuse the same nonce on transport errors.")
def dorapo_retry_run(job_id: UUID, stage_id: str, nonce: UUID) -> dict:
    return dict(job(request("retry_test_run", job_id=str(job_id), stage_id=stage_id, nonce=str(nonce))), nonce=str(nonce))


@server.tool(description="Retry a confirmed transfer on the original paused scan device. No rental, restore or transfer.")
def dorapo_retry_scan(job_id: UUID, nonce: UUID) -> dict:
    return dict(job(request("retry_test_scan", job_id=str(job_id), nonce=str(nonce))), nonce=str(nonce))


@server.tool(description="Recheck the original phone using the interrupted run or event scan ID. Supply checked_job and observed_at (Unix seconds) only after independent operator confirmation of one clear transfer success prompt and one OK on two live frames. Reuse the nonce on retries.")
def dorapo_retry_transfer(job_id: UUID, nonce: UUID, checked_job: UUID | None = None,
                          observed_at: StrictInt | None = None, panel_proof: str | None = None) -> dict:
    options = {}
    if checked_job is not None or observed_at is not None or panel_proof is not None:
        if not isinstance(checked_job, UUID) or type(observed_at) is not int:
            return {"error": "invalid_operator_check"}
        options.update(checked_job=str(checked_job), observed_at=observed_at)
        if panel_proof is not None:
            if type(panel_proof) is not str or not re.fullmatch(r"[0-9a-f]{64}", panel_proof):
                return {"error": "invalid_operator_check"}
            options["panel_proof"] = panel_proof
    return dict(job(request("retry_test_transfer", job_id=str(job_id), nonce=str(nonce), **options)), nonce=str(nonce))


@server.tool(description="Create a separate home verification job for the interrupted run or event scan ID after transfer confirmation and recorded download intent. Briefly enable and disable ADB to read the original phone without input. Success updates the role binding and resumes automatic management.")
def dorapo_verify_home(job_id: UUID, nonce: UUID) -> dict:
    return dict(job(request("verify_test_home", job_id=str(job_id), nonce=str(nonce))), nonce=str(nonce))


@server.tool(description="After confirmed transfer and download request, dismiss recognized login bonus, reward, ticket or notice panels on the original phone and verify the role at home. Use the original run or scan ID and reuse this nonce on retries. Supply calendar_proof and observed_at together only after independently verifying the login bonus calendar, fixed HUD and one bright TAP on both live frames. Send no images or OCR text.")
def dorapo_resume_login(job_id: UUID, nonce: UUID, calendar_proof: str | None = None,
                        observed_at: StrictInt | None = None) -> dict:
    options = {}
    if calendar_proof is not None or observed_at is not None:
        if (type(calendar_proof) is not str or not re.fullmatch(r"[0-9a-f]{64}", calendar_proof)
                or type(observed_at) is not int or not 1 <= observed_at < 2**63):
            return {"error": "invalid_calendar_check"}
        options.update(calendar_proof=calendar_proof, observed_at=observed_at)
    return dict(job(request("resume_test_login", job_id=str(job_id), nonce=str(nonce), **options)), nonce=str(nonce))


@server.tool(description="Verify a free login calendar twice on the original transferred phone, then ask the worker to verify and dismiss it once. Use the interrupted job ID and retry with the same nonce. This is operator-assisted recovery.")
def dorapo_confirm_calendar(job_id: UUID, nonce: UUID) -> dict:
    try:
        with exclusive():
            reader = stp_tools()
            from scripts.dorapo_calendar import confirm_calendar
            return bounded(confirm_calendar(job_id, nonce, call=_request, tools=reader, directory=token_path.parent))
    except BlockingIOError:
        return {"error": "operator_busy"}
    except (ImportError, OSError):
        return {"error": "unavailable"}


@server.tool(description="Read two live frames of the paused original phone after the login calendar. Use the interrupted run or scan ID. Returns only recognized signals and recorded step names, which are intents and do not prove successful taps. Never sends input.")
def dorapo_login_status(job_id: UUID) -> dict:
    try:
        with exclusive():
            reader = stp_tools()
            from scripts.dorapo_calendar import login_status
            return bounded(login_status(job_id, call=_request, tools=reader, directory=token_path.parent))
    except BlockingIOError:
        return {"error": "operator_busy"}
    except (ImportError, OSError):
        return {"error": "unavailable"}


@server.tool(description="Leave existing results on the original phone. Pass the run ID, or a closed unclaimed return ID after a version change. Same ID retrieves the same job. Never rent or start a run.")
def dorapo_return_results(job_id: UUID) -> dict:
    summary = job(request("return_test_results", job_id=str(job_id)))
    if "error" in summary:
        return fields(summary, "error status")
    if summary.get("returnAfter", summary.get("resultFrom")) != str(job_id):
        return {"error": "invalid_result"}
    return fields(summary, "job_id action active result phase resultFrom returnAfter returnClaim returnState")


@server.tool(description="Sync the granted character. May incur rental and AI costs. Retry with the same nonce.")
def dorapo_sync(nonce: UUID) -> dict:
    return dict(job(request("sync_test_role", nonce=str(nonce))), nonce=str(nonce))


@server.tool(description="Stop a single real test job in the current grant.")
def dorapo_stop(job_id: UUID) -> dict:
    return job(request("stop_test_run", job_id=str(job_id)))


def _reattach(job_id, previous_job_id):
    status = _request("get_test_diagnostics")
    recent, blockers = status.get("recent"), status.get("blockers")
    if ("error" in status or not isinstance(blockers, list) or "management_paused" not in blockers
            or "account_busy" in blockers or not isinstance(recent, list) or len(recent) < 2
            or not isinstance(recent[0], dict) or not isinstance(stage := recent[0].get("id"), str) or not stage):
        return {"error": "job_changed"}

    def matches(row, expected):
        return (isinstance(row, dict) and "error" not in row and not row.get("outcome_unknown")
                and all(type(row.get(k)) is type(v) and row[k] == v for k, v in expected.items()))

    run = dict(action="run", active=False, id=stage, count=1, done=0)
    current = dict(run, job_id=str(job_id), result="error", phase="paused", evidence_incomplete=True)
    previous = dict(run, job_id=str(previous_job_id), result="incomplete", phase="off")
    if not matches(recent[0], current) or not matches(recent[1], previous):
        return {"error": "job_changed"}
    for expected in (dict(current, seek_shortage=True, sent=0, verified=0), dict(previous, sent=0, victories=0)):
        if not matches(_request("get_job_log", job_id=expected["job_id"]), expected):
            return {"error": "job_changed"}
    path = token_path.parent / f"stp-{previous_job_id}.json"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        return {"error": "receipt_unavailable"}
    state = json.loads(path.read_text())
    if (not isinstance(state, dict) or state.keys() - {"device", "stage", "nonce", "cost", "sent", "level"}
            or state.get("stage") != stage or state.get("sent") != ["tier"]
            or type(state.get("cost")) is not int or state["cost"] <= 0
            or not isinstance(state.get("nonce"), str) or str(UUID(state["nonce"])) != state["nonce"]
            or not isinstance(state.get("device"), str) or not re.fullmatch(r"vmos-[0-9a-f]{64}", state["device"])):
        return {"error": "receipt_unavailable"}
    project_path()
    from portal.vmos import device_digest
    result = _request("resolve_interrupted_test_run", job_id=str(job_id), step="reattach",
                      device_proof=device_digest(job_id.hex, state["device"]))
    if not matches(result, current):
        return {"error": "reattach_unconfirmed"}
    return {k: result[k] for k in current}


@server.tool(description="Close an interrupted test run, resume management, or reattach the original phone and resume management. Only reattach requires previous_job_id, the immediately preceding run with a local tier receipt. No step starts a run, rents a phone or sends game input.")
def dorapo_resolve_interrupted(job_id: UUID, step: Literal["close", "resume", "reattach"],
                               previous_job_id: UUID | None = None) -> dict:
    if step in ("close", "resume") and previous_job_id is None:
        return job(request("resolve_interrupted_test_run", job_id=str(job_id), step=step))
    if (step != "reattach" or not isinstance(job_id, UUID) or not isinstance(previous_job_id, UUID)
            or job_id == previous_job_id):
        return {"error": "invalid_resolution_options"}
    try:
        with exclusive():
            return _reattach(job_id, previous_job_id)
    except BlockingIOError:
        return {"error": "operator_busy"}
    except (OSError, ValueError, ImportError):
        return {"error": "unavailable"}


@server.tool(description="Read pre-task memory digests, models and ordered observations. Pages start at zero. Match digests across pages. Listed, seen, specific experience and cached tiers apply to visible families only. Missing fields are unknown. Absence does not prove novelty.")
def dorapo_trial(job_id: UUID, page: StrictInt = 0) -> dict:
    from hashlib import sha256

    if type(page) is not int or page < 0:
        return {"error": "invalid_page"}
    project_path()
    from drapo.trial import trial_evidence
    data = request("get_job_log", job_id=str(job_id), metadata_only=True)
    result = job(data)
    if data.get("job_id") == str(job_id):
        settled = (data.get("active") is False and data.get("result") == "success"
                   and data.get("scanPartial") is False)
        evidence = trial_evidence(data.get("action"), data, settled=settled)
        if scan := evidence.get("scan_observations"):
            memory = evidence["memory_start"]
            width = 5 if "specific" in memory else 8
            start = page * width
            total = len(scan["rows"])
            if page and start >= total:
                return {"error": "invalid_page"}
            digest = sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            scan["rows"] = scan["rows"][start:start+width]
            visible = {r["family"] for r in scan["rows"]}
            for key in ("seen", "listed", "specific", "cached"):
                if key in memory:
                    memory[key] = [v for v in memory[key] if v in visible]
            result.update(page=page, total=total, has_more=start+width < total, digest=digest)
        elif page:
            return {"error": "invalid_page"}
        result.update(evidence)
    return bounded(result)


def _caption_counts(row):
    keys = {k for k in row if k.startswith(("caption_close_", "caption_board_"))}
    causes = {"caption_close_" + key for key in ("board_same", "board_changed", "board_unknown", "pending", "assist")}
    if (len(keys & causes) != 1 or keys - causes - {"caption_board_checked", "caption_board_ready"}
            or "caption_board_ready" in keys and "caption_board_checked" not in keys
            or any(type(row[key]) is not int or row[key] != 1 for key in keys)):
        return {}
    return {k: 1 for k in sorted(keys)}


def _caption_hand_counts(row):
    hand = {k: v for k, v in row.items() if k.startswith("caption_hand_")}
    if ("caption_hand_changed" not in hand or not hand.keys() <= {
            "caption_hand_changed", "caption_hand_locked", "caption_hand_late", "caption_hand_ready", "caption_hand_blocked"}
            or any(type(v) is not int or not 1 <= v <= 1024 for v in hand.values())
            or sum(v for k, v in hand.items() if k != "caption_hand_changed") > hand["caption_hand_changed"]):
        return {}
    return hand


@server.tool(description="Inspect a real job. For single-round tests inspect_frames includes retained taps leading to battle (540x1200, last per target, count includes earlier taps). These do not prove the tier matched.")
def dorapo_job(job_id: UUID, inspect_frames: bool = False) -> dict:
    data = request("get_job_log", job_id=str(job_id), **({"inspect_frames": True} if inspect_frames else {}))
    totals = data.get("usage_total", {})
    usage = fields(totals, "micro_usd unpriced input_tokens navigation_micro_usd wait_micro_usd outcome_micro_usd calls navigation outcome wait nav_replays replayed replay_success")
    if data.get("evidence_incomplete") is not True:
        usage.update(_jev(totals))
    misses = ("no_memory", "visual_mismatch", "target_missing", "ambiguous", "stale_frame", "no_progress",
              "wait_expired", "similar_page", "unchanged", "loop", "repeat_pending")
    usage.update({k: v for k, v in fields(totals, " ".join("nav_miss_" + s for s in misses)).items() if v})
    if data.get("action") == "run":
        usage.update(fields(totals, "transfer_replays transfer_success same_event_replays same_event_success graph_hits graph_predictions"))
        usage.update({k: v for k, v in fields(totals, RESULT_KEYS + DEFER_KEYS).items() if v})
        if totals.get("clear_samples") or totals.get("clear_errors") or totals.get("clear_gaps"):
            usage.update(fields(totals, "clear_samples clear_hits clear_segments_hit clear_before_play clear_before_gap clear_gaps clear_errors clear_gap_samples clear_gap_hits"))
    if data.get("action") == "events":
        usage.update(fields(totals, "public_hits new_tiers cache_moves empty_cache_moves title_reports tier_reports reported_rows tier_conflicts"))
        usage.update(fields(data.get("usage", {}).get("0", {}), "checked_titles checked_tiers listed_pending"))
    frames = [row["incident_id"] for row in data.get("incidents", []) if row.get("phase") == "event_run"
              and row.get("has_image") and type(row.get("incident_id")) is int]
    home = [row["incident_id"] for row in data.get("incidents", []) if row.get("phase") in ("login", "download")
            and row.get("has_image") and type(row.get("incident_id")) is int] if data.get("phase") == "paused" else []
    rounds = {}
    if data.get("action") == "run":
        for number, row in sorted(data.get("usage", {}).items(), key=lambda item: int(item[0]))[:11]:
            if not row:
                continue
            counts = {k: v for k, v in fields(row, "calls navigation navigation_micro_usd wait_micro_usd outcome_micro_usd nav_replays replayed replay_success transfer_replays transfer_success same_event_replays same_event_success graph_hits").items() if v}
            counts.update({k: v for k, v in fields(row, RESULT_KEYS + DEFER_KEYS).items() if v})
            counts.update(fields(row, "first_board_samples first_observed_ms first_board_elapsed_ms first_next_ms first_ready first_sent"))
            missed = sum(v for k, v in row.items() if k.startswith("nav_miss_") and type(v) is int)
            if missed:
                counts["nav_misses"] = missed
            if data.get("evidence_incomplete") is True:
                counts["micro_usd"] = row.get("micro_usd")
                _partial_cost(counts)
            else:
                counts.update(_jev(row))
                counts["micro_usd"] = row.get("micro_usd") if row.get("unpriced") == 0 else None
                if not any(row.get(k) for k in ("calls", "navigation", "wait", "outcome", "unpriced", "micro_usd")):
                    counts["micro_usd"] = 0
            rounds["setup" if number == "0" else number] = counts
    if data.get("evidence_incomplete") is True:
        _partial_cost(usage)
    result = dict(job(data), usage=usage, rounds=rounds, replay_ids=frames[:16], home_ids=home[:4])
    if data.get("action") == "events" and data.get("evidence_incomplete") is not True:
        project_path()
        from drapo.trial import scan_costs
        if costs := scan_costs(data.get("usage", {}).get("0")):
            result["scan_costs"] = costs
    if review := _outcome_review(data):
        result["outcome_review"] = review
    if inspect_frames:
        if (data.get("action") == "sync" and not {"home_only", "resume_login", "resultFrom"}.intersection(data) and data.get("active") is False
                and data.get("transfer_check_reason") in (
                "ocr_unavailable", "blocked", "keyboard", "stale", "no_ack", "timeout",
                "prompt_unverified", "precondition", "device", "unknown")):
            result["transfer_check_reason"] = data["transfer_check_reason"]
            result["transfer_ack"] = "not_attempted" if data.get("transfer_ack") == "not_attempted" else "unknown"
            if data.get("operator_checked") is True:
                result["operator_checked"] = True
            if data.get("result") in ("incomplete", "error"):
                probe = data.get("transfer_probe")
                if type(probe) is str and probe in TRANSFER_PROBES:
                    result["transfer_probe"] = probe
                checks = data.get("transfer_checks")
                if (type(checks) is list and 1 <= len(checks) <= 2
                        and all(type(row) is dict and row and row.keys() <= TRANSFER_CHECKS
                                and all(type(value) is bool for value in row.values()) for row in checks)):
                    result["transfer_checks"] = checks
        for name in ("neutral_request_ms", "neutral_frame_ms"):
            if type(data.get(name)) is int and 0 <= data[name] < 2**31:
                result[name] = data[name]
        step = data.get("neutral_next_receipt")
        if (isinstance(step, dict) and type(step.get("returned")) is bool
                and type(step.get("ack_seq")) is int and 2 <= step["ack_seq"] < 2**31
                and all(type(step.get(k)) is int and 0 <= step[k] < limit for k, limit in
                        (("from_x", 540), ("from_y", 1200), ("to_x", 540), ("to_y", 1200)))):
            result["neutral_next_receipt"] = fields(step, "from_x from_y to_x to_y ack_seq returned")
        if (data.get("action") == "run" and data.get("active") is False
                and type(data.get("count")) is int and data["count"] == 1):
            success = data.get("result") == "success" and type(data.get("done")) is int and data["done"] == 1
            worker = (inspect_frames is True and "operatorReceipt" not in data
                      and type(data.get("worker_version")) is str
                      and re.fullmatch("[0-9a-f]{64}", data["worker_version"]))
            if (worker and data.get("job_id") == str(job_id) and data.get("phase") == "off"
                    and data.get("result") == "incomplete" and data.get("id") and not data.get("evidence_incomplete")):
                project_path()
                from drapo.trial import REFILL_DISMISSALS, REFILL_PRECHECKS
                stop = data.get("refill_stop")
                if type(stop) is str and stop in (*REFILL_PRECHECKS, *REFILL_DISMISSALS, "interrupted",
                                                   "activity", "pre_input", "not_closed", "other"):
                    result["refill_stop"] = stop
            inspected_worker = worker and success
            identity, seq = data.get("departure_identity"), data.get("departure_seq")
            if (inspected_worker and type(identity) is str and identity in ("matched", "mismatch", "ambiguous", "unreadable")
                    and type(seq) is int and 1 <= seq < 2**53):
                result.update(departure_identity=identity, departure_seq=seq)
            live = "live_video_stats" in data
            key = "live_video_stats" if live else "video_stats"
            stats = data.get(key)
            span = 630000 if live else 210000
            limits = dict(code=9, fresh=2**31-1, late=2**31-1, span_ms=span, pts_span_ms=span+5000,
                          gap_ms=5000, lag_ms=span, first_ms=8000)
            if (inspect_frames is True and not (live and ("video_stats" in data or "seek_shortage" in data))
                    and type(stats) is dict and stats.keys() == limits.keys()
                    and all(type(v) is int and 0 <= v <= limits[k] for k, v in stats.items())
                    and (stats["code"] != 0 or stats["fresh"] >= 2
                         and min(stats["span_ms"], stats["pts_span_ms"]) > (0 if live else 180000))):
                result[key] = stats
                reason = data.get("live_video_stop")
                if live and data.get("result") == "incomplete" and reason in (
                        "menu_changed", "menu_expired", "proposal_expired", "stopped_or_sequence",
                        "stream_interrupted", "stream_closed", "decision_stopped", "menu_unknown"):
                    result["live_video_stop"] = reason
            if data.get("neutral_return_reconnect") is True:
                result["neutral_return_reconnect"] = True
            unknown = (data.get("outcome_unknown") is True and type(data.get("victories")) is int and data["victories"] == 0)
            complete = (success and type(data.get("sent")) is type(data.get("verified")) is int
                        and data["sent"] == data["verified"] > 0)
            pair, ack = data.get("reward_pair"), data.get("reward_seq")
            if (inspected_worker and complete and data.get("phase") == "off" and "neutral_return_reconnect" not in data
                    and data.get("plays_truncated", False) is False and type(pair) is str
                    and pair in ("increased", "unchanged", "conflict", "changed", "unreadable", "single_panel", "no_panel")
                    and type(ack) is int and 0 < ack < 2**53
                    and ("neutral_next_receipt" not in data or result.get("neutral_next_receipt", {}).get("ack_seq") == ack + 1)):
                result.update(reward_pair=pair, reward_seq=ack)
                if unknown and "outcome_source" not in data and ("sampled_pair" in data or "reward_caption" in data):
                    project_path()
                    from drapo.trial import SAMPLED_PAIRS, reward_caption_evidence
                    sampled = data.get("sampled_pair")
                    if (type(sampled) is str and sampled in SAMPLED_PAIRS
                            and ("neutral_next_receipt" not in data or result["neutral_next_receipt"]["returned"] is True)):
                        result["sampled_pair"] = sampled
                    caption, samples = data.get("reward_caption"), data.get("reward_samples")
                    if pair not in ("no_panel", "single_panel") and reward_caption_evidence(caption, samples):
                        result.update(reward_caption=caption, reward_samples=samples)
            if (inspect_frames is True and complete and data.get("outcome_source") in ("paired_caption", "paired_hud")
                    and type(data.get("victories")) is int and data["victories"] in (0, 1) and not review
                    and data.get("neutral_caption") != ("defeat" if data["victories"] else "clear")
                    and not {"outcome_unknown", "neutral_pair", "neutral_block", "neutral_resource", "gap_pair", "gap_block",
                             "neutral_return_reconnect", "neutral_clear_shadow", "neutral_local_shadow", "operatorReceipt"}.intersection(data)):
                result["outcome_source"] = data["outcome_source"]
            verified = unknown and complete
            if inspect_frames is True and "1" in rounds and data["usage"].keys() <= {"0", "1"}:
                rounds["1"].update(_caption_counts(data["usage"]["1"]))
                rounds["1"].update(_caption_hand_counts(data["usage"]["1"]))
            revisit, steps = data.get("tier_revisit"), data.get("tier_revisit_steps")
            if inspect_frames is True and revisit is not None and revisit != "advanced":
                project_path()
                from drapo.trial import revisit_evidence
                if report := revisit_evidence(revisit, steps, data.get("tier_revisit_stage")):
                    result.update(tier_revisit=revisit, tier_revisit_steps=steps)
                    if "stage" in report:
                        result["tier_revisit_stage"] = report["stage"]
            if (verified and inspect_frames is True and "1" in rounds and data["usage"].keys() <= {"0", "1"}
                    and "outcome_source" not in data):
                row = data["usage"]["1"]
                source, state = data.get("late_caption_source"), data.get("late_caption_state")
                if (type(source) is int and source in (1, 2) and type(state) is int and 0 <= state <= 4
                        and data.get("neutral_caption") == "no_play" and data.get("phase") == "off"
                        and type(data.get("worker_version")) is str and re.fullmatch("[0-9a-f]{64}", data["worker_version"])
                        and not {"neutral_return_reconnect", "operatorReceipt", "neutral_next_receipt"}.intersection(data)
                        and (source == 1 or type(row.get("clear_gaps")) is int and row["clear_gaps"] > 0)):
                    result.update(late_caption_source=source, late_caption_state=state)
                pre = {k: v for k, v in row.items() if k.startswith("pre_gap_")}
                if (not {"neutral_return_reconnect", "operatorReceipt"}.intersection(data)
                        and type(row.get("clear_gaps")) is int and row["clear_gaps"] == 1
                        and pre.keys() == {"pre_gap_pair", "pre_gap_ticket"} and all(type(v) is int for v in pre.values())
                        and 0 <= pre["pre_gap_pair"] <= 4 and 0 <= pre["pre_gap_ticket"] <= 1):
                    rounds["1"].update(pre)
                if data.get("neutral_caption") == "gap_before_review" and "neutral_return_reconnect" not in data:
                    flags = fields(row, "gap_had_candidate gap_same_pair gap_fresh_peer")
                    if (len(flags) == 3 and all(type(n) is int for n in flags.values())
                            and 0 <= flags["gap_fresh_peer"] <= flags["gap_same_pair"] <= flags["gap_had_candidate"] <= 1):
                        rounds["1"].update(flags)
                entries = [k for k in row if k.startswith("tier_return_")]
                counters = [k for k in row if k.startswith("tier_counter_")]
                if (len(entries) == len(counters) == 1
                        and entries[0].removeprefix("tier_return_") in (
                            "missing", "sequence", "entrance", "event", "template", "changed", "ambiguous",
                            "matched", "matched_switch")
                        and counters[0].removeprefix("tier_counter_") in (
                            "readable", "no_selection", "no_glyph", "unreadable", "conflict", "other_conflict")
                        and all(type(row[k]) is int and row[k] == 1 for k in (entries[0], counters[0]))):
                    rounds["1"].update({entries[0]: 1, counters[0]: 1})
                    if (revisit == "advanced" and type(steps) is int and steps in (2, 3)
                            and counters[0] == "tier_counter_readable" and "operatorReceipt" not in data
                            and entries[0] == ("tier_return_matched" if steps == 2 else "tier_return_matched_switch")):
                        result.update(tier_revisit=revisit, tier_revisit_steps=steps)
                if (type(row.get("neutral_independent_clear")) is int and row["neutral_independent_clear"] == 1
                        and data.get("neutral_caption") == "clear" and data.get("neutral_pair") == "blocked"
                        and not {"gap_pair", "gap_block", "neutral_return_reconnect", "operatorReceipt"}.intersection(data)
                        and (data.get("neutral_block") in ("numbers", "symbol", "mixed") and "neutral_resource" not in data
                             or data.get("neutral_block") in ("resource_numbers", "resource_symbol", "resource_mixed")
                             and data.get("neutral_resource") in ("position", "token"))):
                    rounds["1"]["neutral_independent_clear"] = 1
            if verified and "neutral_return_reconnect" not in data:
                pairs = ("clear", "defeat", "unknown", "conflict", "blocked", "hud", "words", "direction", "unpaired")
                blocks = ("conflict", "hard", "masked", "other", "missing", "numbers", "joined", "symbol", "mixed",
                          "resource_numbers", "resource_symbol", "resource_mixed")
                if "gap_pair" in data or "gap_block" in data:
                    row = data.get("usage", {}).get("1")
                    label, block = data.get("gap_pair"), data.get("gap_block")
                    if (inspect_frames is True and label in pairs
                            and not {"neutral_pair", "neutral_block", "neutral_clear_shadow", "neutral_local_shadow"}.intersection(data)
                            and (label, data.get("neutral_caption")) not in (("clear", "defeat"), ("defeat", "clear"))
                            and data.get("neutral_play_gap") is True and type(row) is dict
                            and type(row.get("clear_gaps")) is int and row["clear_gaps"] == 1
                            and ("gap_block" not in data or label == "blocked" and block in blocks)):
                        result["gap_pair"] = label
                        if block:
                            result["gap_block"] = block
                elif data.get("neutral_pair") in pairs:
                    result["neutral_pair"] = data["neutral_pair"]
                    if inspect_frames is True and data["neutral_pair"] == "blocked" and data.get("neutral_block") in blocks:
                        result["neutral_block"] = data["neutral_block"]
                        if (data["neutral_block"] in ("resource_mixed", "resource_numbers", "resource_symbol")
                                and data.get("neutral_resource") in ("token", "position", "anchor", "aligned")):
                            result["neutral_resource"] = data["neutral_resource"]
            if (verified and data.get("neutral_caption") in ("clear", "defeat")
                    and "neutral_local_shadow" not in data and "neutral_clear_shadow" not in data
                    and data.get("neutral_private_kind") in ("digits", "symbol", "other")):
                result["neutral_private_kind"] = data["neutral_private_kind"]
                if type(data.get("neutral_private_hud")) is bool:
                    result["neutral_private_hud"] = data["neutral_private_hud"]
            if unknown and data.get("neutral_caption") == "clear":
                if verified and data.get("neutral_local_shadow") is True and "neutral_local_rejection" not in data:
                    result["neutral_local_shadow"] = True
                elif "neutral_local_shadow" not in data and data.get("neutral_local_rejection") in (
                        "private", "transaction", "defeat", "prompt", "unknown", "fields", "unreadable",
                        "observation", "direction", "hud", "words", "error"):
                    result["neutral_local_rejection"] = data["neutral_local_rejection"]
        if data.get("neutral_caption") in ("clear", "defeat", "unknown", "no_play", "no_candidate",
                                           "gap_before_review", "gap_after_review"):
            result["neutral_caption"] = data["neutral_caption"]
            if data["neutral_caption"] == "clear" and data.get("neutral_clear_shadow") is True:
                result["neutral_clear_shadow"] = True
            elif (data["neutral_caption"] in ("clear", "defeat") and data.get("outcome_unknown") is True
                  and data.get("neutral_rejection") in ("conflict", "words", "observation", "gap", "blocked",
                                                       "fields", "sensitive", "symbol_only", "unreadable", "direction", "error", "runner")):
                result["neutral_rejection"] = data["neutral_rejection"]
            for key in ("neutral_review_gap", "neutral_play_gap", "neutral_caption_sensitive"):
                if type(data.get(key)) is bool:
                    result[key] = data[key]
            if (data.get("action") == "run" and data.get("active") is False and data["neutral_caption"] in ("clear", "defeat")
                    and type(data.get("count")) is int and data["count"] == 1
                    and data.get("neutral_safety") in ("safe", "hud_unreadable", "blocked", "fields", "sensitive",
                                                       "symbol_only", "unreadable")):
                result["neutral_safety"] = data["neutral_safety"]
                if (result.get("neutral_clear_shadow") is True and result.get("neutral_play_gap") is False
                        and type(data.get("sent")) is type(data.get("verified")) is int and data["sent"] == data["verified"] > 0
                        and result["neutral_safety"] in ("safe", "hud_unreadable") and data.get("neutral_clear_qualified") is True):
                    result["neutral_clear_qualified"] = True
        if type(data.get("caption_id")) is int and type(data.get("caption_gap")) is bool:
            result.update(caption_id=data["caption_id"], caption_gap=data["caption_gap"])
        rows = [r for r in data.get("incidents", []) if type(r.get("black_playfield")) is bool and type(r.get("incident_id")) is int]
        result["inspected_frames"] = len(rows)
        calls, reasons, badges, gates = {}, {}, {}, {}
        for row in reversed(rows):
            index = row["incident_id"]
            for decision in row.get("decisions", []):
                if not decision.get("called") or decision.get("model") != "google/gemini-4-neon":
                    continue
                action, miss = decision.get("action"), decision.get("memory_miss")
                ids = decision.get("frame_ids")
                if (row.get("phase") == "event_run" and len(result.get("navigation_motion", ())) < 12
                        and type(decision.get("review_motion")) is bool
                        and isinstance(ids, list) and ids and type(ids[-1]) is int and 0 <= ids[-1] < 2**53):
                    result.setdefault("navigation_motion", []).append([index, ids[-1], decision["review_motion"]])
                if action in ("tap", "swipe", "back", "wait", "stop", "finish", "record_event", "screenshot", "victory", "defeat"):
                    calls.setdefault(action, []).append(index)
                if miss in misses:
                    reasons.setdefault(miss, []).append(index)
                gate = decision.get("target_gate")
                if miss == "target_missing" and gate in ("similarity", "weighted", "strokes", "mixed"):
                    gates.setdefault(gate, []).append(index)
            stars = row.get("star_rows")
            if (stars and isinstance(stars, list) and
                    all(isinstance(s, str) and re.fullmatch(r"(?:[金銀]★[0-9]+)+", s) for s in stars)):
                badges[str(index)] = stars
        if calls:
            result["retained_calls"] = calls
        if reasons:
            result["retained_misses"] = reasons
        if gates:
            result["retained_target_gates"] = gates
        if badges:
            result["retained_star_rows"] = badges
        if data.get("action") == "run":
            project_path()
            from portal.selection import selections as safe_selections

            selections = [dict(incident_id=r["incident_id"], has_image=r.get("has_image") is True, **s)
                          for r in data.get("incidents", []) if r.get("phase") == "selection"
                          for s in safe_selections(r.get("selections"))]
            if selections:
                result["selections"] = selections[:2]
            observed = [dict(incident_id=r["incident_id"], observed_at=r["created"], **fields(r["retained_stp"], "value maximum"))
                        for r in rows if isinstance(r.get("retained_stp"), dict) and r.get("created")]
            if observed:
                result["retained_stp"] = observed[:6]
            clear = {str(r["incident_id"]): r["clear_seen"] for r in rows if type(r.get("clear_seen")) is bool}
            if clear:
                result["retained_clear"] = clear
            trace = data.get("reuse_trace")
            if isinstance(trace, list):
                result["reuse_trace"] = [fields(row, "round key kind action") for row in trace[-12:]
                                         if isinstance(row, dict) and type(row.get("round")) is int
                                         and 1 <= row["round"] <= 2**31 - 1
                                         and isinstance(row.get("key"), str) and re.fullmatch(r"[0-9a-f]{32}", row["key"])
                                         and row.get("kind") in ("model_verified", "replay_verified")
                                         and row.get("action") in ("tap", "swipe", "back", "finish")]
                result["reuse_truncated"] = data.get("reuse_truncated") is True or len(trace) > len(result["reuse_trace"])
            result["black_frames"] = [r["incident_id"] for r in rows if r["black_playfield"]]
            result["battle_indicators"] = [fields(r, "incident_id sp_label cpu_seats") for r in rows
                                           if r.get("sp_label", 0) >= .90 or r.get("cpu_seats")][:8]
    return bounded(result, ("retained_calls", "retained_star_rows", "retained_misses", "battle_indicators", "rounds",
                            "retained_target_gates", "retained_stp", "retained_clear", "navigation_motion"))


@server.tool(description="Compare three ordered single runs of the same target. Check the first teaching against later replay receipts and separately recompute the first comparable card choices. Diagnostic only. No device input or new model calls.")
def dorapo_compare_trials(first: UUID, second: UUID, third: UUID) -> dict:
    project_path()
    from scripts.dorapo_reuse import compare_trials

    if len({first, second, third}) != 3:
        return {"error": "duplicate_job"}
    rows = []
    for key in (first, second, third):
        row = request("get_job_log", job_id=str(key), inspect_frames=True, metadata_only=True)
        if row.get("job_id") != str(key) or row.get("active") is not False:
            return {"error": "job_unavailable_or_active", "job_id": str(key)}
        rows.append(row)
    report = compare_trials(*rows, outcome_review=_outcome_review)
    provenance = []
    for row in rows:
        item = {}
        if row.get("worker_control") == "vmos_session_v1":
            item["worker_control"] = "vmos_session_v1"
        if type(n := row.get("recovery_inputs")) is int and 0 <= n < 2**31:
            item["recovery_inputs"] = n
        if row.get("retry_unverified") is True:
            item["retry_unverified"] = True
        elif "retry_unverified" not in row and type(source := row.get("retry_of")) is str:
            try:
                if str(UUID(source)) == source and source != row["job_id"]:
                    item["retry_of"] = source
            except ValueError:
                pass
        provenance.append(item)
    if any(provenance):
        report["provenance"] = provenance
    return bounded(report)


@server.tool(description="Read 1–6 retained card choices per page. Restart at page 1 after changing page_size. Only seen_on_field confirms play. Policy decisions alone do not prove learned reuse.")
def dorapo_plays(job_id: UUID, page: StrictInt = 1, page_size: StrictInt = 6) -> dict:
    project_path()
    from portal.plays import MAX_PLAYS

    if (type(page_size) is not int or not 1 <= page_size <= 6 or type(page) is not int
            or not 0 <= (page - 1) * page_size < MAX_PLAYS):
        return {"error": "invalid_page"}
    data = request("get_job_log", job_id=str(job_id), inspect_frames=True, metadata_only=True)
    result = job(data)
    rows = data.get("plays")
    if not isinstance(rows, list):
        return dict(result, evidence="unavailable")
    start = (page - 1) * page_size
    result = bounded(dict(result, page=page, retained=len(rows), plays_truncated=data.get("plays_truncated"),
                          plays=rows[start:start + page_size]))
    if result.get("error") == "summary_too_large" and page_size > 1:
        result.update(suggested_page_size=page_size // 2, restart_page=1)
    return result


def _selection_tap(data, job_id, row):
    from portal.selection import selections

    if (data.get("job_id") != str(job_id) or data.get("action") != "run" or data.get("active") is not False
            or type(data.get("count")) is not int or data["count"] != 1 or data.get("moreIncidents") is not False
            or row.get("has_image") is not True or type(row.get("incident_id")) is not int or row["incident_id"] < 1):
        return None
    records = row.get("selections")
    taps = selections(records)
    picks = [s for s in taps if s["target"] == "$difficulty"]
    if (len(picks) != 1 or len(taps) != len(records)
            or sum(r.get("phase") == "selection" or r.get("incident_id") == row["incident_id"]
                   for r in data["incidents"]) != 1):
        return None
    tap, = picks
    if (tap["count"] != 1 or tap["frame"] < 1 or not 273 <= tap["x"] < 531
            or any(s[k] != tap[k] for s in taps for k in ("source", "seq", "frame", "x", "y"))):
        return None
    return tap


def _selection_candidate(data, tap, stages, selection):
    if (any(type(y) is not int or method not in ("badge", "label") for _, y, method in selection)
            or len({key for key, _, _ in selection}) != len(selection)
            or len({y for _, y, _ in selection}) != len(selection)):
        return None
    candidates = [item for item in selection if 185 <= item[1] - 35 <= tap["y"] <= item[1] + 11 < 1098]
    if len(candidates) != 1:
        return None
    stage, anchor, method = candidates[0]
    allowed = [s["id"] for s in stages if type(s.get("id")) is str and s["id"]]
    if allowed.count(stage) != 1 or allowed.count(data.get("id")) != 1:
        return None
    return dict(stage_id=stage, anchor=anchor, method=method, target_match=stage == data["id"])


@server.tool(description="Read granted tiers, visible STP and clears. Selection candidates are retrospective matches against the current catalogue. Optional marker and hand detection describe the retained JPEG.")
def dorapo_tier_evidence(job_id: UUID, incident_id: StrictInt, inspect_marker: StrictBool = False) -> dict:
    scope = request("get_test_scope")
    if not scope.get("sync_role"):
        return {"error": "scope_unavailable"}
    data = request("get_job_log", job_id=str(job_id), inspect_frames=True, metadata_only=True)
    if "error" in data:
        return fields(data, "error status")
    row = next((r for r in data.get("incidents", []) if r.get("incident_id") == incident_id and r.get("has_image")), None)
    if not row or row["phase"] not in ("menu", "events", "event_run", "results", "loss_return", "selection"):
        return {"error": "no_frame"}
    ref = request("get_job_screenshot", job_id=str(job_id), incident_id=incident_id)
    try:
        reader = stp_tools()
        frame = reader.decode(ref["jpeg"])
        stages = scope["stages"]
        result = dict(incident_id=incident_id, observed_at=row["created"])
        tap = _selection_tap(data, job_id, row) if row["phase"] == "selection" else None
        if tap:
            selection = []
            hits = reader.tier_hits(frame, stages, reader.read(frame), selection=selection)
            result.update(tiers=[item for item, _ in hits[:10]], retrospective_only=True,
                          selection_candidate=_selection_candidate(data, tap, stages, selection))
        else:
            result["tiers"] = reader.visible_tiers(frame, stages)
            if row["phase"] == "selection":
                result.update(retrospective_only=True, selection_candidate=None)
        if inspect_marker:
            result["retained_jpeg"] = reader.marker_evidence(frame)
        return bounded(result)
    except Exception:
        return {"error": "unreadable_frame"}


@server.tool(description="Read-only comparison of a paused job's retained home JPEG with the current reference. Cannot verify identity.")
def dorapo_compare_home(job_id: UUID, incident_id: int) -> dict:
    data = request("compare_test_home", job_id=str(job_id), incident_id=incident_id)
    return fields(data, "error status evidence correlation mean_error dx dy correlation_ok error_ok")


TIER_IDENTITY_REASONS_BY_STATE = {
    "unreadable": ("role", "catalogue", "quest", "anchors", "point", "ocr", "box", "title_bounds",
                   "price_bounds", "both_bounds", "empty", "no_exact"),
    "ambiguous": ("duplicate", "duplicate_prices", "duplicate_catalogue", "titles_no_exact",
                  "titles_one_exact", "titles_many_exact"),
    "mismatch": ("price", "other_tier"),
}
TIER_ISSUES = frozenset(("geometry", "price_ocr", "price_value", "count_ocr", "target_delta", "target_ink", "other_value",
                         "price_bounds", "price_duplicate", "count_bounds", "count_duplicate", "count_digits",
                         *(f"title_badge_{row}_{part}" for row in ("target", "neighbor") for part in ("top", "center", "edge")),
                         *(f"{field}_{reason}" for field in ("header", "title_badge", "price_ink", "target_ink", "other_ink")
                           for reason in ("correlation", "strokes"))))


def _tier_comparison(data):
    invalid = {"error": "tiers_unavailable"}
    states = ("advanced", "unchanged", "conflict", "unreadable")
    if (type(data) is not dict or data.get("retrospective_only") is not True
            or type(data.get("tier_change")) is not str or data["tier_change"] not in states):
        return invalid
    extras = data.keys() - {"retrospective_only", "tier_change"}
    if not extras:
        return data
    if (extras != {"issues", "unaligned", "unaligned_issues"}
            or type(data["unaligned"]) is not str or data["unaligned"] not in states):
        return invalid
    for items in (data["issues"], data["unaligned_issues"]):
        if (type(items) is not list or len(items) > len(TIER_ISSUES)
                or any(type(k) is not str or k not in TIER_ISSUES for k in items)
                or items != sorted(set(items))):
            return invalid
    return data


def _replay_tiers(data):
    rows = data.get("tiers")
    invalid = {"error": "tiers_unavailable"}
    if data.get("retrospective_only") is not True or type(rows) is not list or len(rows) > 10:
        return invalid
    selected = []
    for number, row in enumerate(rows, 1):
        if (type(row) is not dict or row.keys() != {"row", "stp", "clears", "selected"}
                or type(row["row"]) is not int or row["row"] != number
                or row["selected"] is not None and type(row["selected"]) is not bool):
            return invalid
        for key, limit in (("stp", 9999), ("clears", 999999)):
            value = row[key]
            if value is not None and (type(value) is not int or not 0 <= value <= limit):
                return invalid
        selected.append(row["selected"])
    if any(flag is not None for flag in selected) and (None in selected or selected.count(True) != 1):
        return invalid
    return dict(retrospective_only=True, tiers=rows)


def _replay_template(data):
    invalid = {"error": "template_unavailable"}
    if type(data) is not dict or data.keys() != {"retrospective_only", "template"} or data["retrospective_only"] is not True:
        return invalid
    template = data["template"]
    if (type(template) is not dict or template.keys() - {"teacher_in_context"} != {"route", "original", "proposal", "sent"}
            or type(template.get("teacher_in_context", False)) is not bool
            or template["route"] not in ("unique", "route_unavailable")):
        return invalid
    unavailable = 0
    for key in ("original", "proposal", "sent"):
        row = template[key]
        if (type(row) is not dict or row.keys() != {"match", "recommendation"}
                or row["match"] not in ("same_point", "other_point", "ambiguous", "target_missing")
                or row["recommendation"] not in ("same_point", "other_point", "other_edge", "miss", "route_unavailable")):
            return invalid
        unavailable += row["recommendation"] == "route_unavailable"
    if unavailable and (unavailable != 3 or template["route"] != "route_unavailable"):
        return invalid
    return data


@server.tool(description="Retrospective cloud comparison of event_run targets, results against earlier defeats, or loss_return against verified menus. Use inspect_tiers for retained rows. Add inspect_tier_identity to check the selection against the current catalogue or reference_incident_id to compare two closed selections of the same target. Historical changes never adjudicate a game. For inspect_template, compare an event_run or selection frame with an earlier selection via reference_incident_id alone.")
def dorapo_replay(job_id: UUID, incident_id: StrictInt, compare_stage_id: str | None = None,
                  reference_incident_id: StrictInt | None = None, inspect_outcome: StrictBool = False,
                  inspect_tiers: StrictBool = False, inspect_template: StrictBool = False,
                  inspect_tier_identity: StrictBool = False) -> dict:
    options = {} if compare_stage_id is None else dict(compare_stage_id=compare_stage_id)
    if type(inspect_tiers) is not bool or type(inspect_template) is not bool or type(inspect_tier_identity) is not bool:
        return {"error": "invalid_replay_options"}
    if inspect_tier_identity:
        if (not inspect_tiers or inspect_template or inspect_outcome is not False or compare_stage_id is not None
                or reference_incident_id is not None):
            return {"error": "conflicting_replay_options"}
        if type(incident_id) is not int or not 0 < incident_id < 2**63:
            return {"error": "invalid_tier_reference"}
        data = request("replay_test_frame", job_id=str(job_id), incident_id=incident_id,
                       inspect_tiers=True, inspect_tier_identity=True)
        if (type(data) is dict and data.get("retrospective_only") is True and type(data.get("tier_identity")) is str
                and data["tier_identity"] in ("matched", "mismatch", "ambiguous", "unreadable")):
            extras = data.keys() - {"retrospective_only", "tier_identity"}
            if not extras or (extras == {"tier_identity_reason"} and type(data["tier_identity_reason"]) is str
                              and data["tier_identity_reason"] in TIER_IDENTITY_REASONS_BY_STATE.get(data["tier_identity"], ())):
                return data
        return {"error": "tiers_unavailable"}
    if inspect_template:
        if compare_stage_id is not None or inspect_tiers or inspect_outcome is not False:
            return {"error": "conflicting_replay_options"}
        if (incident_id == reference_incident_id
                or any(type(v) is not int or not 0 < v < 2**63 for v in (incident_id, reference_incident_id))):
            return {"error": "invalid_template_reference"}
        return _replay_template(request("replay_test_frame", job_id=str(job_id), incident_id=incident_id,
                                        inspect_template=True, reference_incident_id=reference_incident_id))
    if inspect_tiers:
        if compare_stage_id is not None or inspect_outcome is not False:
            return {"error": "conflicting_replay_options"}
        if reference_incident_id is not None:
            if (incident_id == reference_incident_id
                    or any(type(v) is not int or not 0 < v < 2**63 for v in (incident_id, reference_incident_id))):
                return {"error": "invalid_tier_reference"}
            data = request("replay_test_frame", job_id=str(job_id), incident_id=incident_id,
                           inspect_tiers=True, reference_incident_id=reference_incident_id)
            return _tier_comparison(data)
        options["inspect_tiers"] = True
    if inspect_outcome:
        if compare_stage_id is not None or reference_incident_id is not None:
            return {"error": "conflicting_replay_options"}
        options["inspect_outcome"] = True
    if reference_incident_id is not None:
        if compare_stage_id is None:
            return {"error": "missing_comparison_stage"}
        options["reference_incident_id"] = reference_incident_id
    data = request("replay_test_frame", job_id=str(job_id), incident_id=incident_id, **options)
    if inspect_tiers:
        return _replay_tiers(data)
    if "error" in data:
        return fields(data, "error status")
    if inspect_outcome:
        row = data.get("outcome")
        keys = "gray contrast angled_gray angled_contrast verdict"
        if (not isinstance(row, dict) or type(row.get("elapsed_ms")) is not int or row["elapsed_ms"] < 0
                or any(row.get(key) not in ("clear", "defeat", "unknown") for key in keys.split())):
            return {"error": "outcome_unavailable"}
        summary = fields(row, keys + " elapsed_ms")
        for name in ("caption_qualified", "results_seen", "alternate_next_current_only", "central_next_current_only",
                     "next_after_results_current_only", "resource_anchor"):
            if type(row.get(name)) is bool:
                summary[name] = row[name]
        if row.get("next_after_results_position") in ("central", "shifted", "unavailable"):
            summary["next_after_results_position"] = row["next_after_results_position"]
        if (row.get("next_after_results_position") == "shifted"
                and row.get("split_current_only") in ("matched", "missing", "ambiguous", "central", "crossing_only",
                                                       "crossing_with_same_point_alternative", "ordinary", "unavailable")):
            project_path()
            from drapo.trial import RETURN_PRE_STATES, SPLIT_REVIEW
            summary["split_current_only"] = row["split_current_only"]
            guard = row.get("split_guard_current_only")
            if row["split_current_only"] == "matched" and type(guard) is str and (guard == "ready" or guard in RETURN_PRE_STATES):
                summary["split_guard_current_only"] = guard
                if guard in ("pre_symbol", "pre_symbol_joined"):
                    summary.update({k: row[k] for k, values in SPLIT_REVIEW.items()
                                    if type(row.get(k)) is str and row[k] in values})
        if row.get("caption_direction") == "none":
            summary["caption_direction"] = "none"
        elif (row.get("caption_direction") in ("flat", "angled") and type(row.get("caption_score")) in (int, float)
              and -1 <= row["caption_score"] <= 2 and row.get("caption_verdict") in ("clear", "defeat", "unknown")):
            summary.update(fields(row, "caption_direction caption_score caption_verdict"))
            if (row["caption_verdict"] in ("clear", "defeat") and row.get("caption_safety") in
                    ("safe", "hud_unreadable", "fields", "sensitive", "symbol_only", "unreadable", "blocked")):
                summary["caption_safety"] = row["caption_safety"]
        if row.get("button_current_only") in ("unavailable", "missing", "ambiguous", "other", "next", "next_menu"):
            summary["button_current_only"] = row["button_current_only"]
        if row.get("alternate_next_rejection") in ("disabled", "other_label", "blank_label", "other_destination",
                                                   "geometry", "intermediate_only"):
            summary["alternate_next_rejection"] = row["alternate_next_rejection"]
        rewards = row.get("rewards")
        if (isinstance(rewards, dict) and type(rewards.get("panel")) is bool
                and type(rewards.get("elapsed_ms")) is int and rewards["elapsed_ms"] >= 0):
            evidence = dict(panel=rewards["panel"], complete=False, elapsed_ms=rewards["elapsed_ms"])
            if (evidence["panel"] and rewards.get("complete") is True
                    and rewards.get("change") in ("increased", "unchanged", "decreased", "mixed")
                    and all(type(rewards.get(k)) is int and abs(rewards[k]) < 10**11
                            for k in ("xp_delta", "gold_delta"))):
                evidence.update(fields(rewards, "complete change xp_delta gold_delta"))
            summary["rewards"] = evidence
        return {"outcome": summary}
    if compare_stage_id is not None:
        row = data.get("comparison")
        if not isinstance(row, dict):
            return {"error": "comparison_unavailable"}
        keys = ("elapsed_ms stars costs candidates historical_version_verified historical_expiry_verified "
                "geometry_only labels paired reference_labels reference_costs reference_paired "
                "source_available current_reference "
                "posthoc reference_complete_before "
                "source_inside target_inside")
        summary = {k: v for k, v in fields(row, keys).items() if type(v) in (int, bool)}
        for key in ("old_point_on_source", "gesture_on_target", "page_same", "page_similar"):
            if type(row.get(key)) is bool:
                summary[key] = row[key]
        if isinstance(row.get("stability"), dict):
            checks = fields(row["stability"], "role badges focus body stable_list stable_preview stable_table")
            summary["stability"] = {k: v for k, v in checks.items() if type(v) is bool}
        for name in ("source", "target"):
            if isinstance(row.get(name), dict):
                checks = fields(row[name], "main subtitle badge touch reference_cost current_cost")
                summary[name] = {k: v for k, v in checks.items() if type(v) is bool}
        if row.get("unknown") in ("role", "catalogue", "badge_page", "ocr_timeout", "unavailable", "stage",
                                  "reference_required", "reference_role", "reference_badge_page", "source_point",
                                  "target_point", "row_mismatch"):
            summary["unknown"] = row["unknown"]
        return bounded(dict(retrospective_only=True, comparison=summary))
    for name in ("loss_return", "defeat"):
        row = data.get(name)
        if not isinstance(row, dict):
            continue
        counts = fields(row, "samples whole_matches partition_matches")
        if counts.get("samples") == 0:
            counts["evidence"] = "insufficient"
        for key in ("earlier_ids", "whole_ids", "partition_ids"):
            counts[key] = [i for i in row.get(key, [])[:8] if type(i) is int and i > 0]
        return bounded({"retrospective_only": True, name: counts})
    result = {name: fields(data.get(name, {}), "action miss prior_action prior_miss source_count route_count "
                           "eligible_templates ambiguous_templates context_ambiguous located_templates "
                           "context_located distinct_points tap_agreement")
              for name in ("private", "shared")}
    result["retrospective_only"] = True
    for name in ("private", "shared"):
        row, summary = data.get(name, {}), result[name]
        for key in ("point", "without_new_examples"):
            point = row.get(key)
            if isinstance(point, list) and len(point) == 2 and all(type(n) is int and 0 <= n <= 1000 for n in point):
                summary[key] = point
        if row.get("without_new_examples") == summary.get("prior_miss"):
            summary.update(fields(row, "without_new_examples"))
        candidates = row.get("candidates", [])
        if len(candidates) >= 32:
            summary["candidates_truncated"] = True
            continue
        for target in ("$difficulty", "$event"):
            hits = [c for c in candidates if c.get("target") == target]
            if not hits:
                continue
            hit = hits[0]
            if len(hits) != 1 or hit.get("reason") or hit.get("count") != 1:
                summary[target] = "uncertain"
            elif (isinstance(hit.get("point"), list) and len(hit["point"]) == 2
                  and all(type(n) is int and 0 <= n <= 1000 for n in hit["point"])):
                summary[target] = dict(point=hit["point"], **fields(hit, "source route"))
    result["transfer"] = fields(data.get("shared", {}).get("transfer", {}),
                                "events templates matched_events page_events labels descriptions agrees updated_since_start prefix_events prior_transfer prior_same_event sibling_links sibling_match "
                                "linked_matches linked_anchors linked_agree ambiguous_prefix sibling_points depart_panel depart_hits")
    views = data.get("shared", {}).get("transfer", {}).get("prior_views", [])
    if views:
        result["prior_views"] = [fields(row, "incident_id exact unchanged similar target_present same_point ambiguous")
                                 for row in views[:8]]
    return bounded(result, ("prior_views",))


if __name__ == "__main__":
    if sys.argv[1:] == ["--install"]:
        from getpass import getpass
        from tempfile import NamedTemporaryFile

        if not sys.stdin.isatty():
            sys.exit("請使用互動終端機。")
        value = getpass("Drapo 測試權杖（輸入不會顯示） ").strip()
        scope = request("get_test_scope", token=value)
        if not value.startswith("drapo_test_") or "stages" not in scope:
            sys.exit("雲端未確認授權，原設定保持不變。")
        token_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=token_path.parent, delete=False) as temp:
            temp.write(value)
        Path(temp.name).replace(token_path)
        print("已安裝，長期有效。" if scope["expires"] is None else "已安裝，有效至 " + scope["expires"])
    else:
        server.run()
