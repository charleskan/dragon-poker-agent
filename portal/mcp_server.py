from base64 import b64encode
from collections import Counter
from datetime import datetime, timedelta
import re
import secrets
from typing import Literal
from uuid import UUID, uuid5

import httpx

from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import F
from fastapi import Body, FastAPI, HTTPException, Path, Request
from fastapi.responses import Response
from fastapi_mcp import FastApiMCP
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ImageContent
from pydantic import StrictInt

from drapo.quests import CATALOGUE
from drapo.semantic import GROUPS, HANDLERS
from drapo.trial import RETURN_STATES, scan_costs
from scripts.dashboard import PAGES, SP, STOPS, catalogue
from . import jobs
from .accounts import visible
from .audience import PHASES
from .game import value
from .http import Problem
from .jobs import (RECOVERY_STATUS, REFILL_STOPS, catalogue_for, departure_report, independent_clear_row,
                   late_caption_report, matches_home_request, matches_refill_parent, matches_result_request, reward_report,
                   tier_revisit_report, valid_calendar_receipt, valid_operator_receipt, verified_plays)
from .mcp_access import authenticate, authenticate_test
from .models import Job, ScreenIncident
from .pool import LOST, pending_removals
from .screen_api import _has_image
from .selection import selections as _selections
from .screen_log import (CAPTION_CLOSE_KEYS, CAPTION_HAND_KEYS, DEFER_KEYS, GAP_OBSERVATION_KEYS, JEV_KEYS, MAX_DECISIONS, MAX_IMAGES, MAX_IMAGE_BYTES, MAX_REUSE,
                         NAV_MISS_KEYS, NEUTRAL_CAPTIONS, NEUTRAL_LOCAL_REJECTIONS, NEUTRAL_PAIRS, NEUTRAL_PAIR_BLOCKS,
                         NEUTRAL_PRIVATE_KINDS, NEUTRAL_REJECTIONS, NEUTRAL_RESOURCE_BLOCKS, NEUTRAL_RESOURCES,
                         NEUTRAL_SAFETY, PRE_GAP_KEYS, REPLAY_KEYS, SCAN_KEYS, normalize_phase, recent_decisions)


TEST_TOOLS = ("retry_test_run", "retry_test_scan", "compare_test_home", "scan_test_events", "sync_test_role", "get_test_scope", "start_test_run", "stop_test_run", "get_job_log", "get_job_screenshot",
              "replay_test_frame", "get_test_diagnostics", "resolve_interrupted_test_run", "retry_test_transfer",
              "verify_test_home", "resume_test_login", "return_test_results")
READ_TOOLS = ("list_characters", "list_stages", "get_progress", "get_job_log", "get_job_screenshot")
JOB_PHASES = {
    *PHASES, "check", "queued", "waiting", "paused", "stopped", "migrating", "preview", "login",
    "transfer", "handoff", "download", "role", "inventory", "discover", "events", "navigate", "battle",
    "results", "returned",
}
LABELS = {
    *PAGES.values(), *SP.values(), *STOPS.values(), *RECOVERY_STATUS.values(),
    "已加入工作佇列。", "檢查本機關卡資料", "已分配位置，正在核對角色。",
    "已核對報價及備份，正在租用一部香港 V08。", "正在還原已預裝 Dragon Poker 的 V08 備份。",
    "已核對還原結果，等候 Android 上線。", "正在為已核對的 V08 建立專用 ADB 連線。",
    "正在核對遊戲標題頁與兩個空白引繼欄。", "已向遊戲送出一次，正在核對結果。",
    "正在核對原機的引繼完成提示，不會重送。",
    "遊戲已確認引繼完成，正在核對原機首頁。", "已核對下載提示，正在等候遊戲資料。",
    "已核對原機及還原紀錄，沒有新租或再次還原。", "未能核對原機遊戲版本，已保留原機。",
    "已接上 VMOS 香港 V08，正在核對遊戲。", "正在核對遊戲首頁及角色名稱", "已核對 VMOS 專屬角色首頁。",
    "正在讀取主卡組和 SP", "正在核對活動清單", "未能完整核對活動，保留已確認的項目。",
    "未能核對活動清單，保留上次活動紀錄。", "未能核對活動清單。保留上次活動紀錄。", "部分活動的難度仍待核對。",
    "已關閉 VMOS ADB，不會續租。", "已結束裝置操作，正在辨認角色資料",
    "正在核對初始草原入口。", "已確認通關，等待結算", "已確認手牌上場", "正在重連畫面",
    "已從活動選單返回，正在核對角色首頁。", "已進入普通地下城，等候冒險選單。",
    "已選擇一起冒險，等候區域清單。", "已選擇一星旅立ちエリア，等候初始草原。",
    "已核對初始草原，正在確認體力和 9 STP 費用。", "主頁已確認，部分裝備未核對，保留上次裝備資料。",
    "已停止同步", "已依要求停止", "已達本次操作或時間上限", "重讀後仍無法核對畫面，已停止",
}
SCAN_WARNING = (
    r"(?:未能從首頁開啟特別地下城。|未能核對活動清單或橫幅。|未能核對活動詳情或地下城入口。|"
    r"未能核對活動難度頁。|未能確認已返回角色首頁。)"
    r"(?:選單已變更，沒有繼續操作。|未能核對活動選單或首頁按鈕。|模型與本地選單核對結果不一致，沒有送出操作。)?"
    r"(?:未能確認已返回角色首頁。|已返回角色首頁。)?"
)
PROGRESS_LINE = re.compile(
    r"已記錄 [0-9]+ 個活動、[0-9]+ 個難度。|正在探索活動和難度|部分活動尚未讀到難度。|未完成活動探索。|活動掃描已達工作時限。|"
    r"(?:已回到選單，完成第 |已完成 )[0-9]{1,5} 輪|已讀取 [0-9]{1,3} 個活動。|核對體力 [0-9]{1,4}/[0-9]{1,4} STP|"
    r"(?:已綁定角色，)?(?:已同步角色首頁|未能讀取首頁數值，保留上次角色資料)(?:、主卡組和 SP 裝備|，部分裝備未能讀取，請重新同步)?"
    r"。(?:已記錄 [0-9]+ 個活動、[0-9]+ 個難度，其中 [0-9]+ 個可[刷選]。|"
    r"看到 [0-9]{1,3} 個活動，核對到 [0-9]{1,3} 個難度。|保留上次活動紀錄。)"
    rf"(?:{SCAN_WARNING}|部分活動的難度仍待核對。|部分活動尚未讀到難度。|未完成活動探索。|活動掃描已達工作時限。)?|"
    rf"(?:{SCAN_WARNING}|未能完整核對活動，保留已確認的項目。)(?:保留上次活動紀錄。)?"
)


TRANSFER_CHECK_REASONS = {
    "無法辨認畫面，請核對文字辨認程式。": "ocr_unavailable",
    "未能核對遊戲引繼，沒有重送。": "blocked",
    "遊戲輸入欄正在使用，已停止讀取。": "keyboard",
    "VMOS 畫面序號已改變，未送出點擊。": "stale",
    "VMOS 畫面時間無效，未送出點擊。": "stale",
    "VMOS 畫面已超過 8 秒，未送出點擊。": "stale",
    "未收到 VMOS 操作確認，沒有重送。": "no_ack",
    "未能核對遊戲引繼頁，請在 VMOSCloud 查看原機。": "timeout",
    "未能核對遊戲引繼完成提示，沒有確認。": "prompt_unverified",
    "不能接續引繼完成核對，沒有操作。": "precondition",
    "未能核對 VMOS 租期、裝置或連線，已停止。請在 VMOSCloud 核對原機及 ADB 狀態。": "device",
}


LIVE_VIDEO_STOPS = {
    "選單已變更，沒有操作。": "menu_changed",
    "選單畫面已過期，沒有操作。": "menu_expired",
    "選單提案已過期，沒有操作。": "proposal_expired",
    "任務已停止或手機操作序號已變更。": "stopped_or_sequence",
    "串流已中斷，未再次操作。": "stream_interrupted",
    "串流未能正常運作，已確認關閉。": "stream_closed",
    "Agent 回報無法完成目前目標。": "decision_stopped",
    "未能辨認目前遊戲選單，沒有操作。": "menu_unknown",
}


def _label(text):
    if type(text) is str and len(text) <= 128 and (text in LABELS or PROGRESS_LINE.fullmatch(text)):
        return text
    return None


def _choice(value, choices, default="unknown"):
    return value if type(value) is str and value in choices else default


def _counts(data, fields):
    if type(data) is not dict:
        return {}
    return {k: data[k] for k in fields if type(data.get(k)) is int and 0 <= data[k] <= 2**31 - 1}


def _neutral_mark(row, prefix, labels):
    keys = [k for k in row if k.startswith(prefix)]
    if (len(keys) == 1 and (label := keys[0].removeprefix(prefix)) in labels
            and type(value := row[keys[0]]) is int and value == 1):
        return label


def _jev_usage(row):
    if type(row) is not dict or not all(type(row.get(k)) is int for k in JEV_KEYS):
        return {}
    calls, unpriced, amount = (row[k] for k in JEV_KEYS)
    if not (0 <= unpriced <= calls < 2**31 and 0 <= amount < 2**53 and (calls > unpriced or not amount)):
        return {}
    return {k: row[k] for k in JEV_KEYS}


def _add_jev(total, row, *, first):
    if not first and "jev_calls" not in total:
        return
    if "jev_calls" in row:
        for key in JEV_KEYS:
            total[key] = total.get(key, 0) + row[key]
        if total["jev_calls"] < 2**31 and total["jev_nano_usd"] < 2**53:
            return
    for key in JEV_KEYS:
        total.pop(key, None)


def _reuse_trace(rows, count):
    return [dict(round=row["round"], key=row["key"], kind=row["kind"], action=row["action"])
            for row in rows[-MAX_REUSE:] if isinstance(row, dict)
            and type(row.get("round")) is int and 1 <= row["round"] <= count
            and isinstance(row.get("key"), str) and re.fullmatch(r"[0-9a-f]{32}", row["key"])
            and row.get("kind") in ("model_verified", "replay_verified")
            and row.get("action") in ("tap", "swipe", "back", "finish")]


def _summary(job):
    data = job.detail if type(job.detail) is dict else {}
    key = data.get("id")
    stage = key if type(key) is str and (key in CATALOGUE or re.fullmatch(r"(scan|evt)-[a-f0-9]{24}", key)) else None
    result = dict(job_id=str(job.pk), active=job.active, updated=job.updated, id=stage,
                  action=_choice(job.action, {"refresh", "run", "preview", "link", "sync", "events"}),
                  result=_choice(job.result, {"pending", "running", "success", "stopped", "incomplete", "error"}),
                  phase=_choice(data.get("phase", "check"), JOB_PHASES), **_counts(data, ("count", "done")))
    if not job.active and job.result == "error" and data.get("phase") == "paused" and data.get("message") == LOST:
        result["evidence_incomplete"] = True
    return result


def _log(job):
    data = job.detail if type(job.detail) is dict else {}
    result = dict(**_summary(job), created=job.created, message=_label(data.get("message")),
                  **_counts(data, ("seconds", "sent", "verified", "victories", "activityCount", "tierCount", "runnableTierCount")))
    version = data.get("worker_version")
    if isinstance(version, str) and re.fullmatch(r"[0-9a-f]{64}", version):
        result["worker_version"] = version
    if type(data.get("scanPartial")) is bool:
        result["scanPartial"] = data["scanPartial"]
        if data["scanPartial"] and result["message"] and result["message"].endswith("活動掃描已達工作時限。"):
            result["scanTimeout"] = True
    if data.get("outcome_unknown") is True:
        result["outcome_unknown"] = True
    if "scanStage" in data:
        result["scanStage"] = _choice(data["scanStage"], {
            "home", "event_list", "collab", "difficulty", "return_home", "done"})
    events = data.get("events")
    result["events"] = [
        dict(text=_label(e.get("text")), tone=_choice(e.get("tone"), {"normal", "good", "warn"}, "normal"),
             **_counts(e, ("t",))) for e in (events[-70:] if type(events) is list else []) if type(e) is dict
    ]
    route = data.get("route")
    if type(route) is dict:
        result["route"] = dict(cue=_choice(route.get("cue"), HANDLERS),
                               handler=_choice(route.get("handler"), GROUPS),
                               source=_choice(route.get("source"), {"local", "memory", "vision", "verified"}),
                               motion=_choice(route.get("motion"), {"new", "moving", "steady"}),
                               **_counts(route, ("frames", "span", "epoch", "dropped")))
    if isinstance(data.get("usage"), dict):
        fields = ("calls", "navigation", "outcome", "wait", "micro_usd", "elapsed_ms", "unpriced",
                  "navigation_micro_usd", "wait_micro_usd", "outcome_micro_usd",
                  "input_tokens", "images_sent", "images_repeated", *SCAN_KEYS,
                  "memory", "replayed", "replay_success", "local_waits", "wait_success",
                  "nav_replays", "battle_ms", "local_observe_ms", "clear_samples", "clear_hits", "clear_segments_hit",
                  "clear_before_play", "clear_before_gap", "clear_gaps", "clear_errors", "clear_gap_samples",
                  "clear_gap_hits", *CAPTION_CLOSE_KEYS, *REPLAY_KEYS, *NAV_MISS_KEYS)
        result["usage"] = {n: _counts(row, fields) for n, row in data["usage"].items()
                           if re.fullmatch(r"[0-9]{1,8}", str(n))}
        totals = result["usage_total"] = {key: sum(row.get(key, 0) for row in result["usage"].values()) for key in fields}
        if not result.get("evidence_incomplete") and len(result["usage"]) == len(data["usage"]):
            for i, (n, row) in enumerate(result["usage"].items()):
                row.update(_jev_usage(data["usage"][n]))
                _add_jev(totals, row, first=i == 0)
                if job.action == "events" and n == "0":
                    row.update(scan_costs(data["usage"][n]))
        first = _counts(data["usage"].get("1"), ("first_board_samples", "first_observed_ms", "first_board_elapsed_ms",
                                                 "first_next_ms", "first_ready", "first_sent"))
        if first.get("first_board_samples") == 1:
            result["usage"]["1"].update(first)
        def percent(part, total):
            return round(part * 100 / total, 1) if total else None

        measured = all("nav_replays" in row for row in result["usage"].values() if row.get("navigation"))
        navigation = totals["nav_replays"] + totals["navigation"]
        totals["navigation_replay_percent"] = percent(totals["nav_replays"], navigation) if measured else None
        rows = result["usage"].values()
        if all("graph_hits" in r for r in rows if r.get("graph_predictions")):
            totals["graph_hit_percent"] = percent(totals["graph_hits"], totals["graph_predictions"])
        else:
            totals["graph_hit_percent"] = None
        results = totals["result_replays"] + totals["outcome"]
        measured = all("result_replays" in r for r in rows if r.get("outcome"))
        totals["result_replay_percent"] = percent(totals["result_replays"], results) if measured else None
        totals["local_observe_percent"] = percent(totals["local_observe_ms"], totals["battle_ms"])
        totals["replay_success_percent"] = percent(totals["replay_success"], totals["replayed"])
        totals["repeated_image_percent"] = percent(totals["images_repeated"], totals["images_sent"])
        local = totals["replayed"] + totals["local_waits"]
        attempts = local + totals["calls"]
        totals["system1_percent"] = percent(local, attempts)
        totals["micro_usd_per_new_tier"] = (totals["micro_usd"] / totals["new_tiers"]
                                           if totals["new_tiers"] and not totals["unpriced"]
                                           and not result.get("evidence_incomplete") else None)
    result["routes"] = _counts(data.get("routes"), (
        "local", "recovery", "memory", "replayed", "replay_success", "vision", "jev", "verified",
        "local_waits", "wait_success", "public_hits", "new_tiers", *REPLAY_KEYS))
    return result


def _priced(rows):
    return bool(rows) and all(
        not row.get("unpriced") and (
            ("micro_usd" in row and row.get("unpriced") == 0)
            or (bool(row) and not any(row.get(k) for k in ("calls", "navigation", "outcome", "wait", "micro_usd")))
        ) for row in rows.values())


def _evidence(campaign, scope):
    history = campaign.filter(action__in=["run", "events"])
    closed = history.filter(active=False)
    selected = None
    if scope == "latest":
        selected = closed.filter(detail__worker_version__regex="^[0-9a-f]{64}$").order_by(
            "-created", "-pk").values_list("detail__worker_version", flat=True).first()
    result = dict(scope=scope, selected_worker=selected, active=history.filter(active=True).count())
    seen, versions = set(), set()
    groups, rounds = {}, {}
    for job in closed.only("created", "updated", "detail", "action", "result", "active").order_by("created", "pk").iterator():
        log = _log(job)
        stage = log.get("id") if job.action == "run" else None
        first = bool(stage and stage not in seen)
        if stage:
            seen.add(stage)
        version = log.get("worker_version")
        if scope == "latest" and (not selected or version != selected):
            continue
        if version:
            versions.add(version)
        result.setdefault("since", job.created)
        result["through"] = job.created
        category = "scans" if job.action == "events" else (
            "ordinary" if stage in CATALOGUE and not CATALOGUE[stage].event else "special" if stage else "unclassified")
        group = groups.setdefault(category, Counter())
        rows, total = log.get("usage", {}), log.get("usage_total", {})
        incomplete = log.get("evidence_incomplete") is True
        unknown = job.action == "run" and (incomplete or log.get("outcome_unknown") is True)
        group.update(jobs=1, successful_jobs=int(job.result == "success" and not unknown), missing_worker=int(not version),
                     incomplete_cost_jobs=int(incomplete or not _priced(rows)), known_micro_usd=total.get("micro_usd", 0),
                     unpriced=total.get("unpriced", 0), calls=total.get("calls", 0))
        _add_jev(group, total, first=group["jobs"] == 1)
        if job.action == "events":
            group.update(partial=int(bool(log.get("scanPartial"))), timeouts=int(bool(log.get("scanTimeout"))),
                         complete=int(job.result == "success" and log.get("scanStage") == "done"
                                      and log.get("scanPartial") is False))
            continue
        group.update(victories=log.get("victories", 0), unknown_jobs=int(unknown),
                     missing_wins=int(unknown or "victories" not in log),
                     setup_micro_usd=rows.get("0", {}).get("micro_usd", 0),
                     first_stage_ids=int(first), missing_first_round=int(first and not rows.get("1")))
        for number, row in rows.items():
            if number == "0" or not row:
                continue
            bucket = "first" if first and number == "1" else "later"
            stats = rounds.setdefault(category, {}).setdefault(bucket, Counter())
            stats.update(rows=1, incomplete_cost_rows=int(incomplete or not _priced({number: row})),
                         known_micro_usd=row.get("micro_usd", 0))
            _add_jev(stats, row, first=stats["rows"] == 1)
            stats.update(_counts(row, ("navigation", "nav_replays", "replayed", "replay_success",
                                       "transfer_replays", "transfer_success", "same_event_replays", "same_event_success")))
    for category, group in groups.items():
        record = result[category] = dict(group)
        if category != "scans":
            record.update(rounds.get(category, {}))
            record["usd_per_win"] = (group["known_micro_usd"] / (1e6 * group["victories"])
                                     if group["victories"] and not group["missing_wins"]
                                     and not group["incomplete_cost_jobs"] else None)
    result["worker_count"] = len(versions)
    return result


def _incidents(jobs):
    if not settings.CLOUD:
        return ScreenIncident.objects.none()
    return ScreenIncident.objects.filter(job_id__in=jobs.values("pk")).exclude(phase="caption")


def _captions(jobs):
    if not settings.CLOUD:
        return ScreenIncident.objects.none()
    return ScreenIncident.objects.filter(_has_image(), phase="caption", job_id__in=jobs.filter(
        action="run", active=False).values("pk"), created__gte=F("job__created"), created__lte=F("job__updated"))


def _retained_jpeg(rows, incident_id):
    raw = rows.filter(_has_image(), pk=incident_id).values_list("screenshot", flat=True).first()
    if not raw or len(raw) > MAX_IMAGE_BYTES or raw[:3] != b"\xff\xd8\xff" or raw[-2:] != b"\xff\xd9":
        raise HTTPException(404, "No retained image")
    return bytes(raw)


def _template_tap(proposal, selection):
    from drapo.vision_agent import MODEL

    taps = _selections(selection.decisions)
    if (len(taps) != 1 or len(selection.decisions) != 1 or taps[0]["target"] != "$difficulty"
            or taps[0]["source"] != "model" or taps[0]["count"] != 1):
        return
    records = proposal.decisions
    if proposal.attempts != 1 or type(records) is not list or len(records) < 2 or len(records) % 2:
        return
    decisions = recent_decisions(records)
    if len(decisions) != len(records):
        return
    model, ack = decisions[-2:]
    if (model["model"] != MODEL or model["action"] != "tap" or model["outcome"] != "proposed"
            or not model["called"] or model.get("target_box_supplied") is not True
            or ack["model"] != "local" or ack["action"] != "tap" or ack["outcome"] != "acknowledged"
            or records[-1].get("called") is not False or ack.get("template_source") != "model"
            or not model.get("frame_ids") or model["frame_ids"] != ack.get("frame_ids")
            or not 0 < model["frame_ids"][-1] < taps[0]["frame"] or not model["timestamp"] or not ack["timestamp"]):
        return
    before, frame = proposal.created, min(model["frame_ids"])
    for i in range(len(records) - 4, -1, -2):
        hit, done = decisions[i:i+2]
        ids = hit.get("frame_ids", [])
        if (hit["reason"] != "memory_hit" or hit["outcome"] != "proposed" or done["outcome"] != "acknowledged"
                or any(d["model"] != "local" or d["action"] != "tap" or not d["timestamp"] for d in (hit, done))
                or records[i].get("called") is not False or records[i+1].get("called") is not False
                or len(ids) != 1 or ids != done.get("frame_ids") or not 0 < ids[0] < frame):
            return
        started = datetime.fromisoformat(hit["timestamp"])
        if not selection.job.created <= started < datetime.fromisoformat(done["timestamp"]) < before:
            return
        before, frame = started, ids[0]
    if (proposal.created <= datetime.fromisoformat(model["timestamp"]) <= selection.created
            <= datetime.fromisoformat(ack["timestamp"]) <= selection.job.updated):
        return taps[0]


def _inspect_template(grant, history, job, incident_id, reference_id):
    from django.utils import timezone
    from .menu_session import MENU_MAX_AGE
    from .replay_frame import replay_template

    if not (grant.all_stages and grant.scan_events and grant.sync_role and job.tenant.provider == "vmos"):
        raise HTTPException(403, "Template comparison unavailable")
    denied = HTTPException(404, "No verified template comparison")
    if job.active or job.action != "run" or _counts(job.detail, ("count",)).get("count") != 1:
        raise denied
    stage = job.detail.get("id")
    quest = catalogue_for(job.tenant).get(stage) if type(stage) is str else None
    if not quest or not quest.vmos_event or quest.until and quest.until <= timezone.now():
        raise denied
    targets = _incidents(history.filter(pk=job.pk)).filter(
        phase__in=("event_run", "selection"), created__range=(job.created, job.updated))
    raw = _retained_jpeg(targets, incident_id)
    teachers = history.filter(action="run", active=False, result="success", detail__id=stage, updated__lt=job.created)
    frames = _incidents(teachers)
    selection = frames.filter(pk=reference_id, phase="selection").select_related("job").defer("screenshot").first()
    if not selection:
        raise denied
    teacher = selection.job
    frames = frames.filter(job=teacher)
    if (_counts(teacher.detail, ("count", "done")) != {"count": 1, "done": 1}
            or teacher.detail.get("reuse_truncated") is not False or not teacher.created <= selection.created <= teacher.updated
            or frames.filter(phase="selection").exclude(pk=reference_id).exists()):
        raise denied
    start = max(teacher.created, selection.created - timedelta(seconds=MENU_MAX_AGE))
    prior = list(frames.filter(phase="event_run", created__gte=start, created__lt=selection.created)
                 .defer("screenshot")[:2])
    if len(prior) != 1 or not (tap := _template_tap(prior[0], selection)):
        raise denied
    result = replay_template(job, quest, raw, teacher=teacher, tap=tap,
                             proposal=_retained_jpeg(frames, prior[0].pk), sent=_retained_jpeg(frames, reference_id))
    if result is None:
        raise denied
    return result


def _tier_selection(history, job, incident_id):
    import cv2 as cv
    import numpy as np

    if job.action != "run" or job.active or _counts(job.detail, ("count",)).get("count") != 1:
        raise HTTPException(404, "No closed single run")
    frames = _incidents(history.filter(pk=job.pk)).filter(phase="selection")
    denied = HTTPException(404, "No unique difficulty selection")
    seen, selected = set(), None
    for pk, records in frames.values_list("pk", "decisions")[:3]:
        taps = _selections(records)
        if not taps or len(taps) != len(records):
            raise denied
        for tap in taps:
            if tap["target"] in seen:
                raise denied
            seen.add(tap["target"])
            if pk == incident_id and tap["target"] == "$difficulty":
                if (tap["count"] != 1 or tap["frame"] < 1
                        or any(other[k] != tap[k] for other in taps for k in ("source", "seq", "frame", "x", "y"))):
                    raise denied
                selected = records, (tap["x"], tap["y"])
    if not selected:
        raise denied
    records, point = selected
    frames = frames.filter(decisions=records, created__range=(job.created, job.updated))
    raw = _retained_jpeg(frames, incident_id)
    try:
        image = cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_COLOR)
    except cv.error:
        image = None
    if image is None or image.shape != (1200, 540, 3):
        raise HTTPException(404, "Invalid retained frame")
    return image, point


def _inspect_tiers(history, job, incident_id, reference_incident_id):
    from .tier_rule import TIER_ISSUES, inspect_tier_counts, tier_retrospective

    image, point = _tier_selection(history, job, incident_id)
    if reference_incident_id is not None:
        target = job.detail.get("id")
        prior = history.exclude(pk=job.pk).filter(screen_incidents__pk=reference_incident_id,
                                                  updated__lt=job.created).first()
        if (type(target) is not str or not target.strip() or not prior
                or type(prior.detail) is not dict or prior.detail.get("id") != target):
            raise HTTPException(404, "No earlier matching run")
        before, origin = _tier_selection(history, prior, reference_incident_id)
        diagnostics = {}
        state = tier_retrospective(before, origin, image, point, diagnostics=diagnostics)
        states = ("advanced", "unchanged", "conflict", "unreadable")
        invalid = HTTPException(404, "Invalid tier comparison")
        if type(state) is not str or state not in states:
            raise invalid
        if diagnostics:
            if (diagnostics.keys() != {"issues", "unaligned", "unaligned_issues"}
                    or type(diagnostics["unaligned"]) is not str or diagnostics["unaligned"] not in states):
                raise invalid
            for items in (diagnostics["issues"], diagnostics["unaligned_issues"]):
                if (type(items) is not list or len(items) > len(TIER_ISSUES)
                        or any(type(k) is not str or k not in TIER_ISSUES for k in items)
                        or items != sorted(set(items))):
                    raise invalid
        return dict(retrospective_only=True, tier_change=state, **diagnostics)
    tiers = inspect_tier_counts(image, point)
    invalid = HTTPException(404, "Invalid tier measurements")
    if type(tiers) is not list or len(tiers) > 10:
        raise invalid
    for index, row in enumerate(tiers, 1):
        if (type(row) is not dict or row.keys() != {"row", "stp", "clears", "selected"}
                or type(row["row"]) is not int or row["row"] != index
                or row["selected"] is not None and type(row["selected"]) is not bool
                or any(row[k] is not None and (type(row[k]) is not int or not 0 <= row[k] <= limit)
                       for k, limit in (("stp", 9999), ("clears", 999999)))):
            raise invalid
    flags = [r["selected"] for r in tiers]
    if any(v is not None for v in flags) and (None in flags or flags.count(True) != 1):
        raise invalid
    return dict(retrospective_only=True, tiers=tiers)


def _tier_followup(frames, job, stage, incident_id, created):
    if (job.action != "run" or job.active or job.result != "success" or job.detail.get("id") != stage
            or job.detail.get("count") != 1 or job.detail.get("done") != 1):
        return
    events = frames.filter(phase="event_run", pk=incident_id, attempts=1)
    decisions = events.values_list("decisions", flat=True).first()
    if (not isinstance(decisions, list) or len(decisions) >= MAX_DECISIONS
            or any(not isinstance(d, dict) or d.get("outcome") == "failed" for d in decisions)
            or [d.get("action") for d in decisions if d.get("called")] != ["tap"]):
        return
    rows = list(frames.filter(phase="selection").only("created", "decisions")[:2])
    if len(rows) != 1 or not created < rows[0].created <= created + timedelta(seconds=20):
        return
    row = rows[0]
    taps = _selections(row.decisions)
    if (len(taps) != 1 or len(row.decisions) != 1 or taps[0]["target"] != "$difficulty"
            or taps[0]["source"] != "model" or taps[0]["count"] != 1):
        return
    try:
        return _retained_jpeg(frames, row.pk)
    except HTTPException:
        return


def _loss_finish(job, phase="loss_return"):
    detail = job.detail
    if (not isinstance(detail, dict) or detail.get("outcome_unknown") or detail.get("plays_truncated") or detail.get("reuse_truncated")
            or any(type(detail.get(k)) is not int or detail[k] != n
                   for k, n in (("count", 1), ("done", 1), ("victories", 0)))):
        return
    rows = list(job.screen_incidents.exclude(phase__in=("selection", "caption")).order_by("pk").only(
        "phase", "attempts", "decisions")[:MAX_IMAGES + 1])
    if not rows or len(rows) > MAX_IMAGES or rows[-1].phase != "loss_return":
        return
    steps = []
    defeat = None
    for row in rows:
        if not isinstance(row.decisions, list) or len(row.decisions) >= MAX_DECISIONS:
            return
        decisions = recent_decisions(row.decisions)
        if len(decisions) != len(row.decisions) or row.attempts != sum(d["called"] for d in decisions):
            return
        if row is rows[-1] and (len(decisions) != 1 or decisions[0]["action"] != "finish"):
            return
        if (row.phase == "results" and len(decisions) == 1 and decisions[0]["action"] == "defeat"
                and decisions[0]["model"] != "local"):
            defeat = row.pk
        if row.phase in ("results", "loss_return"):
            steps.extend((row.phase, d["action"], d["outcome"], d["called"]) for d in decisions
                         if (d["action"], d["outcome"]) != ("wait", "waiting"))
    if steps == [("results", "defeat", "proposed", True),
                 ("loss_return", "tap", "proposed", True),
                 ("loss_return", "tap", "acknowledged", False),
                 ("loss_return", "finish", "proposed", True)]:
        return defeat if phase == "results" else rows[-1].pk


def _loss_comparison(history, job, raw, phase="loss_return"):
    import cv2 as cv
    import numpy as np
    from .jev_menu import menu_image
    from .visual_memory import menu_vector, similar

    def vector(data):
        try:
            image = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
            if image is not None and image.shape == (1200, 540, 3):
                return menu_vector(menu_image(image))
        except cv.error:
            return

    query = vector(raw)
    if phase == "results" and query is None:
        raise HTTPException(404, "No retained image")
    earlier, whole, partitions = [], [], []
    sources = history.filter(action="run", active=False, stop="", result="success", updated__lt=job.created,
                             detail__count=1, detail__done=1, detail__victories=0).order_by("-updated", "-pk")
    if query and any(query):
        for source in sources.only("detail")[:MAX_IMAGES]:
            pk = _loss_finish(source, phase)
            if not pk:
                continue
            try:
                frames = source.screen_incidents.filter(phase=phase, created__lt=job.created)
                previous = vector(_retained_jpeg(frames, pk))
            except HTTPException:
                continue
            if not previous or not any(previous):
                continue
            earlier.append(pk)
            if similar(query, previous, whole=True):
                whole.append(pk)
            if similar(query, previous):
                partitions.append(pk)
    counts = dict(samples=len(earlier), whole_matches=len(whole), partition_matches=len(partitions),
                  earlier_ids=earlier[:8], whole_ids=whole[:8], partition_ids=partitions[:8])
    if not earlier:
        counts["evidence"] = "insufficient"
    return {"defeat" if phase == "results" else "loss_return": counts}


def _history(jobs, *, inspect_frames=False, metadata_only=False, scan=False, path=(), created=None, stamina=False, closed_run=False):
    incidents = _incidents(jobs)
    if not inspect_frames:
        incidents = incidents.exclude(phase="selection")
    rows = list(incidents.annotate(has_image=_has_image()).order_by("-has_image", "-pk").values(
        "id", "phase", "created", "updated", "attempts", "decisions", "has_image")[:MAX_IMAGES + 1])
    inspected = {}
    if inspect_frames and not metadata_only:
        import cv2 as cv
        import numpy as np
        from drapo.skills import SkillReader
        from drapo.window import black_playfield, menu_pixels

        skills = SkillReader()
        ids = {row["id"]: row["phase"] for row in rows[:MAX_IMAGES] if row["has_image"]}
        for pk, raw in _incidents(jobs).filter(_has_image(), pk__in=ids).values_list("pk", "screenshot").iterator(chunk_size=4):
            if not raw or len(raw) > MAX_IMAGE_BYTES or bytes(raw[:3]) != b"\xff\xd8\xff" or bytes(raw[-2:]) != b"\xff\xd9":
                continue
            frame = cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_COLOR)
            if frame is not None:
                inspected[pk] = dict(black_playfield=black_playfield(menu_pixels(frame)), **skills.battle_indicators(frame))
                if closed_run and ids[pk] in ("results", "loss_return") and frame.shape == (1200, 540, 3):
                    try:
                        from .vmos_panels import seen
                        hit = seen(frame, "clear")
                        if type(hit) is bool:
                            inspected[pk]["clear_seen"] = hit
                    except Exception:
                        pass
                if stamina and frame.shape == (1200, 540, 3):
                    from .vmos_hud import battle_hud, evidence_balance, read_stats
                    stats = read_stats(frame)
                    if type(stats.get("stones")) is int and not battle_hud(inspected[pk]):
                        values = evidence_balance(frame, stats)
                        if values:
                            inspected[pk]["retained_stp"] = dict(value=values[0], maximum=values[1])
                if scan:
                    from .scan_stars import star_rows
                    inspected[pk]["star_rows"] = star_rows(frame)
                    if path:
                        from .replay_frame import scan_match
                        inspected[pk].update(scan_match(path, frame, created))
    incidents = []
    for row in sorted(rows[:MAX_IMAGES], key=lambda row: -row["id"]):
        row["incident_id"] = row.pop("id")
        row.update(inspected.get(row["incident_id"], {}))
        row["phase"] = normalize_phase(row["phase"])
        if row["phase"] == "selection":
            row["selections"] = _selections(row["decisions"])
            row["decisions"] = []
        decisions = recent_decisions(row["decisions"])
        row["decisions"] = [d for d in decisions[:-10] if d["called"] or d.get("template_source")] + decisions[-10:]
        incidents.append(row)
    return dict(incidents=incidents, moreIncidents=len(rows) > MAX_IMAGES)


def _admin(request):
    user = authenticate(request.headers.get("authorization"))
    if not user:
        raise HTTPException(401, "MCP authorization expired")
    return user


def _game(request, game_id):
    tenant = visible(_admin(request)).filter(pk=game_id, enabled=True).first()
    if not tenant:
        raise HTTPException(404, "Unknown game")
    return tenant


def _grant(request, *, lock=False):
    grant = authenticate_test(request.headers.get("authorization"), lock=lock)
    if not grant:
        raise HTTPException(401, "Test grant expired")
    return grant


def _grant_jobs(grant):
    return Job.objects.filter(tenant_id=grant.tenant_id, actor_id=grant.user_id, action__in=grant.actions, pk__in=grant.job_ids)


def _result_status(grant, job):
    receipt = jobs.return_receipt(job)
    if not receipt or not _result_source(grant, UUID(receipt["resultFrom"])):
        return {}
    status = {"resultFrom": receipt["resultFrom"]}
    if ("returnAfter" in receipt or "returnClaim" in receipt) and not jobs.result_history(grant, job):
        return {}
    if "returnAfter" in receipt:
        status["returnAfter"] = receipt["returnAfter"]
    if receipt.get("returnClaim") in ("unclaimed", "claimed"):
        status["returnClaim"] = receipt["returnClaim"]
    state = job.detail.get("returnState")
    if type(state) is str and state in RETURN_STATES:
        status["returnState"] = state
    return status


def _result_source(grant, source):
    if grant.tenant.provider != "vmos" or not grant.sync_role or str(source) not in grant.job_ids:
        return False
    runs = _grant_jobs(grant).filter(pk=source, action="run", active=False, result="incomplete")
    if not grant.all_stages:
        runs = runs.filter(detail__id__in=grant.stage_ids)
    return runs.exists()


def _transfer_source(history, previous, home_only):
    source = history.filter(pk=previous, active=False, action__in=("run", "events")).values_list("action", "result").first()
    return source is not None and (source[1] == "incomplete" or source[0] == "run" and not home_only)


@transaction.atomic
def _login_scope(request, job_id, *, after_bonus):
    from .models import Tenant
    from .pool import RecoveryRequired, transfer_retry_slot
    from .vmos import device_digest
    from .vmos_panels import LOGIN_PROMPTS

    denied = HTTPException(404, "No eligible login device")
    grant = _grant(request, lock=True)
    tenant = Tenant.objects.select_for_update().filter(pk=grant.tenant_id, enabled=True, provider="vmos").first()
    if (not tenant or not grant.sync_role or not grant.pool_grant or grant.pool_grant != tenant.pool.get("grant")
            or str(job_id) not in grant.job_ids or tenant.jobs.filter(active=True).exists()):
        raise denied
    try:
        slot = transfer_retry_slot(tenant, grant.user, str(job_id), home_only=True)
    except RecoveryRequired:
        raise denied from None
    prompts = slot.receipt.get("login_prompts", [])
    if (type(prompts) is not list or any(type(p) is not str or p not in LOGIN_PROMPTS for p in prompts)
            or ("bonus" in prompts) is not after_bonus or len(prompts) != len(set(prompts))
            or not re.fullmatch(r"vmos-[0-9a-f]{64}", slot.device or "")):
        raise denied
    salt = secrets.token_hex(16)
    proof = dict(salt=salt, digest=device_digest(salt, slot.device))
    if after_bonus:
        return dict(login_device_proof=proof, login_prompts=prompts)
    return dict(calendar_device_proof=proof)


def _jobs(request, job_id):
    if request.app.state.test:
        return _grant_jobs(_grant(request)).filter(pk=job_id)
    tenants = visible(_admin(request)).filter(enabled=True).exclude(pk__in=pending_removals().values("pk"))
    return Job.objects.filter(pk=job_id, tenant_id__in=tenants.values("pk"))


def _matches_run_modes(job, video_probe=False, seek_shortage=False, live_video=False, tier_revisit=False, refill_done_from=None):
    return (jobs.matches_video_request(job, video_probe) and jobs.matches_shortage_request(job, seek_shortage)
            and jobs.matches_live_request(job, live_video) and jobs.matches_revisit_request(job, tier_revisit)
            and jobs.matches_refill_request(job, refill_done_from))


def _start(grant, stage_id, nonce, action="run", previous=None, rounds=None, *, checked_job=None, observed_at=None,
           panel_proof=None, home_only=False, resume_login=False, calendar_proof=None, result_from=None,
           video_probe=False, seek_shortage=False, live_video=False, tier_revisit=False, refill_done_from=None):
    count = grant.rounds if rounds is None else rounds
    if action not in grant.actions or (action == "run" and not grant.all_stages and stage_id not in grant.stage_ids):
        raise HTTPException(403, "Stage outside grant")
    modes = video_probe, seek_shortage, live_video, tier_revisit
    if (any(type(mode) is not bool for mode in modes) or sum(modes) > 1
            or refill_done_from is not None and (not isinstance(refill_done_from, UUID) or any(modes))):
        raise HTTPException(400, "Invalid test run options")
    if (any(modes) or refill_done_from is not None) and (
            action != "run" or previous is not None or type(rounds) is not int or rounds != 1
            or any(modes) and (grant.tenant.provider != "vmos" or not grant.pool_grant
                               or grant.pool_grant != grant.tenant.pool.get("grant"))):
        raise HTTPException(403, "This option requires one new test round on the granted phone")
    calendar = None
    if calendar_proof is not None:
        calendar = dict(proof=calendar_proof, at=observed_at)
        if (not resume_login or checked_job is not None or panel_proof is not None
                or not valid_calendar_receipt(calendar) or not 1 <= observed_at < 2**63):
            raise HTTPException(409, "Calendar check requires a login resume and both observation fields")
    elif ((checked_job is None) != (observed_at is None)
            or panel_proof is not None and (checked_job is None or not jobs.valid_panel_proof(panel_proof))
            or checked_job is not None and (action != "sync" or previous is None or home_only)):
        raise HTTPException(409, "Operator check requires a transfer retry and both observation fields")
    history = _grant_jobs(grant)
    return_after = None
    if result_from is not None:
        if (action != "sync" or previous is not None or stage_id is not None or rounds is not None
                or home_only or resume_login or not isinstance(result_from, UUID)
                or nonce != uuid5(result_from, "return-results")):
            raise HTTPException(409, "Invalid results return")
        if not _result_source(grant, result_from):
            parent = history.filter(pk=result_from, action="sync", active=False, result="incomplete").first()
            if (not parent or not (status := _result_status(grant, parent))
                    or parent.detail.get("phase") != "off" or status.get("returnClaim") != "unclaimed"):
                raise HTTPException(409, "Invalid prior results return")
            return_after, result_from = parent.pk, UUID(status["resultFrom"])
    if (type(home_only) is not bool or home_only and action != "sync"
            or type(resume_login) is not bool or resume_login and not home_only):
        raise HTTPException(409, "Invalid home verification request")
    if action == "sync" and (home_only or previous is not None) and (
            not isinstance(previous, UUID) or not _transfer_source(history, previous, home_only)):
        raise HTTPException(409, "Recheck requires the original granted run or event scan")
    if home_only and (not grant.pool_grant or grant.pool_grant != grant.tenant.pool.get("grant")):
        raise HTTPException(403, "Home verification outside grant")
    if action == "run" and previous:
        source = history.filter(pk=previous, action="run", active=False).first()
        if (not source or source.detail.get("id") != stage_id or count != 1
                or not jobs.matches_revisit_request(source, False) or not jobs.matches_refill_request(source, None)):
            raise HTTPException(409, "Unknown prior run")
    proof = {"proof": panel_proof} if panel_proof is not None else {}
    receipt = dict(job=str(checked_job), at=observed_at, **proof) if checked_job is not None else None
    prior = history.filter(request_key=nonce).first()
    if prior:
        origin = str(previous) if previous else None
        if (prior.action != action or not matches_result_request(prior, result_from, return_after)
                or not matches_home_request(prior, home_only, origin, resume_login=resume_login)
                or action == "sync" and (prior.detail.get("recheckTransfer") != origin
                                         or prior.detail.get("calendarReceipt") != calendar
                                         or prior.detail.get("operatorReceipt") != receipt)
                or action == "run" and (prior.detail.get("id") != stage_id or prior.detail.get("count") != count
                                        or prior.detail.get("retryOf") != origin
                                        or not _matches_run_modes(prior, *modes, refill_done_from))):
            raise HTTPException(409, "Nonce already used for a different batch")
        return prior
    if grant.budget_micro_usd:
        spent = 0
        for active, detail in history.values_list("active", "detail"):
            if active:
                raise HTTPException(409, "Previous batch still active")
            for row in detail.get("usage", {}).values():
                if row.get("unpriced"):
                    raise HTTPException(409, "Previous batch contains unpriced calls")
                spent += row.get("micro_usd", 0)
        if spent >= grant.budget_micro_usd:
            raise HTTPException(409, "Test cost threshold reached")
    if action == "run":
        job = jobs.start_test_run(grant.user, grant.tenant_id, stage_id, count, nonce, grant, previous=previous,
                                  video_probe=video_probe, seek_shortage=seek_shortage, live_video=live_video,
                                  tier_revisit=tier_revisit, refill_done_from=refill_done_from)
        if not _matches_run_modes(job, *modes, refill_done_from):
            raise HTTPException(409, "Test run options mismatch")
    elif result_from is not None:
        options = {"return_after": return_after} if return_after is not None else {}
        job = jobs.start_test_operation(grant, action, nonce, result_from=result_from, **options)
        if not matches_result_request(job, result_from, return_after):
            raise HTTPException(409, "Results return mismatch")
    elif home_only:
        options = {"resume_login": True} if resume_login else {}
        if calendar is not None:
            options.update(calendar_proof=calendar_proof, observed_at=observed_at)
        job = jobs.start_test_operation(grant, action, nonce, previous, home_only=True, **options)
        if (not matches_home_request(job, True, str(previous), resume_login=resume_login)
                or job.detail.get("calendarReceipt") != calendar):
            raise HTTPException(409, "Home verification job mismatch")
    elif checked_job is not None:
        job = jobs.start_test_operation(grant, action, nonce, previous, checked_job=checked_job, observed_at=observed_at, **proof)
        if job.detail.get("operatorReceipt") != receipt:
            raise HTTPException(409, "Operator verification job mismatch")
    else:
        job = jobs.start_test_operation(grant, action, nonce, previous)
    grant.job_ids.append(str(job.pk))
    grant.save(update_fields=["job_ids"])
    return job


def _mutate(request, operation, *args, **kwargs):
    close_old_connections()
    try:
        with transaction.atomic():
            grant = _grant(request, lock=True)
            job = operation(grant, *args, **kwargs)
            summary = _summary(job)
            if kwargs.get("result_from") is not None:
                status = _result_status(grant, job)
                if not status:
                    raise HTTPException(409, "Invalid results receipt")
                return {**{k: summary[k] for k in ("job_id", "action", "active", "result", "phase")}, **status}
            return summary
    except Problem as exc:
        raise HTTPException(exc.status, exc.message) from exc
    finally:
        close_old_connections()


def _last_stamina(grant):
    if not grant.sync_role:
        return {}
    profile = grant.tenant.profile
    row = profile.get("stp") if isinstance(profile, dict) else None
    if not isinstance(row, dict) or row.get("source") != "device":
        return {}
    stamina, before = row.get("value"), row.get("beforeBattle", False)
    if type(stamina) is not int or stamina < 0 or type(before) is not bool:
        return {}
    try:
        at = datetime.fromisoformat(row.get("at"))
    except (TypeError, ValueError):
        return {}
    if at.tzinfo is None:
        return {}
    return dict(last_stamina=dict(value=stamina, observed_at=at.isoformat(), before_battle=before))


def _coverage(grant):
    if not (grant.all_stages and grant.scan_events):
        return {}
    data = grant.tenant.activities
    if not isinstance(data, dict) or not isinstance(data.get("observations"), list):
        return {}
    rows = [r for r in data["observations"] if isinstance(r, dict) and isinstance(r.get("levels"), list)]
    tiers = sum(len(r["levels"]) for r in rows)
    finished = data.get("complete") is True
    progress = data.get("exploring")
    reported = tiers if finished else 0
    empty = sum(not r["levels"] for r in rows)
    listed_without_tiers = empty if finished else 0
    partial = 0
    if not finished and isinstance(progress, list):
        for row in rows:
            match = next((p for p in progress if isinstance(p, list) and p[:2] == [row.get("title"), row.get("until")]), None)
            if match and len(match) == 2:
                reported += len(row["levels"])
                listed_without_tiers += not row["levels"]
            elif match and isinstance(match[2], list):
                read = sum(isinstance(t, dict) and t.get("name") in match[2] for t in row["levels"])
                reported += read
                listed_without_tiers += not read
                partial += 0 < read < len(row["levels"])
    pages = data.get("scanCache", {})
    pages = pages.get("pages") if isinstance(pages, dict) else None
    saved = [v for v in pages.values() if isinstance(v, list)] if isinstance(pages, dict) else []
    return dict(titles=len(rows), titles_without_tiers=empty, listed_without_tiers=listed_without_tiers, tiers=tiers,
                reported_tiers=reported, unreviewed_tiers=tiers-reported, partial_titles=partial,
                exploring=bool(progress), reached_home=finished,
                cached_pages=len(saved), empty_pages=saved.count([]))


def _stop(grant, job_id):
    if str(job_id) not in grant.job_ids:
        raise HTTPException(404, "Unknown test job")
    return jobs.stop_test_run(grant.user, grant.tenant_id, job_id, grant)


def tools(*, test=False):
    service = FastAPI(title="Drapo", docs_url=None, redoc_url=None, openapi_url=None)

    service.state.test = test
    if test:
        @service.get("/scope", operation_id="get_test_scope")
        def scope(request: Request, calendar_job_id: UUID | None = None, login_job_id: UUID | None = None):
            """Read allowed stages and current assignment availability without reserving a device."""
            close_old_connections()
            try:
                if calendar_job_id is not None and login_job_id is not None:
                    raise HTTPException(400, "Select one login scope")
                if calendar_job_id is not None:
                    return _login_scope(request, calendar_job_id, after_bonus=False)
                if login_job_id is not None:
                    return _login_scope(request, login_job_id, after_bonus=True)
                grant = _grant(request)
                t = grant.tenant
                quests = catalogue_for(t)
                stages = catalogue({k: q for k, q in quests.items() if not q.unlock and not q.expired()}
                                   if grant.all_stages else {k: quests[k] for k in grant.stage_ids if k in quests})
                prior = _grant_jobs(grant).filter(action="run", active=False).order_by().values_list("detail__id", flat=True)
                previous = {key for key in prior.distinct() if isinstance(key, str)}
                for stage in stages:
                    stage["previous_job"] = stage["id"] in previous
                slot = jobs.test_slots(t).first() if t.pool else None
                available = slot is not None if t.pool else bool(t.device and jobs.lease_current(t))
                automatic = bool(grant.pool_grant and grant.pool_grant == jobs.test_pool_grant(t, grant.user))
                result = dict(rounds=grant.rounds, expires=grant.expires.isoformat() if grant.expires else None,
                              automatic_pool=automatic, all_stages=grant.all_stages,
                              scan_events=grant.scan_events, sync_role=grant.sync_role,
                              original_device_available=available, stages=stages,
                              missing=[k for k in grant.stage_ids if k not in quests])
                if slot and automatic and grant.sync_role and t.provider == "vmos":
                    from .pool import _closed_assignment
                    from .vmos import device_digest
                    if (re.fullmatch(r"vmos-[0-9a-f]{64}", slot.device or "") and _closed_assignment(slot, t)
                            and not t.jobs.filter(active=True).exists()):
                        salt = secrets.token_hex(16)
                        result["device_proof"] = dict(salt=salt, digest=device_digest(salt, slot.device))
                return result
            finally:
                close_old_connections()

        @service.get("/diagnostics", operation_id="get_test_diagnostics",
                     description="Read dispatch blockers, active backup, recent granted jobs, Gemini cost and replayable frame IDs.")
        def diagnostics(request: Request, evidence: str = ""):
            from .master_api import summary
            from .worker_version import worker_version

            close_old_connections()
            try:
                grant = _grant(request)
                campaign = _grant_jobs(grant)
                if evidence:
                    return dict(evidence=_evidence(campaign, evidence))
                tenant = grant.tenant
                master = summary()
                blockers = []
                if tenant.pool and master["updateRequired"]:
                    blockers.append("master_update_required")
                if grant.pool_grant:
                    if tenant.pool.get("paused"):
                        blockers.append("management_paused")
                    if tenant.pool.get("shared") and grant.pool_grant == tenant.pool.get("grant"):
                        from . import pool
                        from .models import PoolSlot
                        from django.utils import timezone
                        try:
                            if pool._pending_order(PoolSlot.objects.all(), grant.user, timezone.now()):
                                blockers.append("order_pending")
                        except pool.RecoveryRequired:
                            blockers.append("order_review")
                    if grant.pool_grant != jobs.test_pool_grant(tenant, grant.user):
                        blockers.append("dispatch_consent_changed")
                elif not (jobs.test_slots(tenant).exists() if tenant.pool else tenant.device and jobs.lease_current(tenant)):
                    blockers.append("original_device_unavailable")
                if Job.objects.filter(tenant=tenant, active=True).exists():
                    blockers.append("account_busy")
                recent = []
                for job in campaign.order_by("-created")[:10]:
                    log = _log(job)
                    usage = log.get("usage_total", {})
                    priced = not log.get("evidence_incomplete") and _priced(log.get("usage", {}))
                    wins = log.get("victories") if job.action == "run" else None
                    frames = _incidents(campaign.filter(pk=job.pk)).filter(
                        _has_image(), phase="event_run").order_by("-pk").values_list("pk", flat=True)[:8]
                    metrics = {k: log[k] for k in ("outcome_unknown", "scanPartial", "scanStage", "scanTimeout", "activityCount",
                                                "tierCount", "runnableTierCount") if k in log}
                    if job.action == "run" and (first := log.get("usage", {}).get("1")):
                        snapshot = _counts(first, ("navigation", "nav_replays", "transfer_replays", "transfer_success",
                                                   "same_event_replays", "same_event_success", *DEFER_KEYS, "unpriced"))
                        if first.get("unpriced") == 0 and not log.get("evidence_incomplete"):
                            snapshot.update(_counts(first, ("micro_usd", "navigation_micro_usd")))
                        metrics["first_round"] = snapshot
                    recent.append(dict(_summary(job), **metrics, worker_version=log.get("worker_version"),
                                       victories=wins, replay_ids=list(frames),
                                       micro_usd=usage.get("micro_usd") if priced else None,
                                       usd_per_win=usage["micro_usd"] / (wins * 1e6)
                                       if priced and wins and not log.get("outcome_unknown") else None))
                return dict(web_code_version=worker_version(), blockers=blockers, coverage=_coverage(grant),
                            master={k: master[k] for k in ("state", "gameVersion", "versionCode", "updateRequired")},
                            recent=recent, **_last_stamina(grant))
            finally:
                close_old_connections()

        @service.get("/runs/{job_id}/home/{incident_id}", operation_id="compare_test_home")
        def compare(request: Request, job_id: UUID, incident_id: int = Path(ge=1, le=2**63 - 1)):
            close_old_connections()
            try:
                rows = _jobs(request, job_id).filter(active=False, result="incomplete", detail__phase="paused",
                                                     tenant__provider="vmos")
                job = rows.select_related("tenant").first()
                if not job:
                    raise HTTPException(404, "Unknown paused job")
                raw = _retained_jpeg(_incidents(rows).filter(phase__in=["login", "download"]), incident_id)
                from .replay_frame import compare_home
                return compare_home(job.tenant.signature, raw)
            finally:
                close_old_connections()

        @service.get("/runs/{job_id}/replay/{incident_id}", operation_id="replay_test_frame")
        def replay(request: Request, job_id: UUID, incident_id: int = Path(ge=1, le=2**63 - 1),
                   compare_stage_id: str | None = None, reference_incident_id: int | None = None,
                   inspect_outcome: bool = False, inspect_tiers: bool = False, inspect_template: bool = False,
                   inspect_tier_identity: bool = False):
            """Compare event_run to current memory, results to earlier defeats, or loss_return to confirmed returns.
            Use inspect_tiers for historical counts. Add reference_incident_id for a retrospective same-target comparison
            or inspect_tier_identity for the selected row's identity against the current catalogue only."""
            close_old_connections()
            try:
                grant = _grant(request)
                history = _grant_jobs(grant)
                scoped = history.filter(pk=job_id)
                job = scoped.select_related("tenant").first()
                if not job:
                    raise HTTPException(404, "Unknown test job")
                if inspect_tier_identity:
                    from .tier_rule import TIER_IDENTITIES, TIER_IDENTITY_REASONS_BY_STATE, inspect_tier_identity as identify
                    if (not inspect_tiers or inspect_template or inspect_outcome or compare_stage_id is not None
                            or reference_incident_id is not None):
                        raise HTTPException(400, "Conflicting replay options")
                    image, point = _tier_selection(history, job, incident_id)
                    stage = job.detail.get("id")
                    if type(stage) is not str or not stage or not (grant.all_stages or stage in grant.stage_ids):
                        raise HTTPException(403, "Stage outside grant")
                    quest = catalogue_for(job.tenant).get(stage)
                    if not quest or quest.key != stage:
                        raise HTTPException(404, "Stage no longer available")
                    diagnostics = {}
                    state = identify(job.tenant, quest, image, point, diagnostics=diagnostics)
                    if type(state) is not str or state not in TIER_IDENTITIES:
                        raise HTTPException(404, "Invalid tier identity")
                    if diagnostics and (diagnostics.keys() != {"tier_identity_reason"}
                                        or type(diagnostics["tier_identity_reason"]) is not str
                                        or diagnostics["tier_identity_reason"] not in TIER_IDENTITY_REASONS_BY_STATE.get(state, ())):
                        raise HTTPException(404, "Invalid tier identity reason")
                    return dict(retrospective_only=True, tier_identity=state, **diagnostics)
                if inspect_template:
                    if inspect_outcome or inspect_tiers or compare_stage_id is not None or reference_incident_id is None:
                        raise HTTPException(400, "Conflicting replay options")
                    return _inspect_template(grant, history, job, incident_id, reference_incident_id)
                if inspect_tiers:
                    if inspect_outcome or compare_stage_id is not None:
                        raise HTTPException(400, "Conflicting replay options")
                    return _inspect_tiers(history, job, incident_id, reference_incident_id)
                from .replay_frame import replay_frame
                if inspect_outcome:
                    from .replay_frame import replay_outcome
                    if compare_stage_id is not None or reference_incident_id is not None:
                        raise HTTPException(400, "Conflicting replay options")
                    if job.action != "run" or job.active:
                        raise HTTPException(404, "No closed run")
                    frames = _incidents(scoped).filter(phase__in=("results", "loss_return"),
                                                        created__range=(job.created, job.updated))
                    outcome = replay_outcome(_retained_jpeg(frames, incident_id), job.tenant)
                    if outcome is None:
                        raise HTTPException(404, "Invalid retained frame")
                    return dict(outcome=outcome)
                if reference_incident_id is not None and compare_stage_id is None:
                    raise HTTPException(400, "Missing comparison stage")
                if compare_stage_id is not None:
                    from django.utils import timezone
                    from .cloud_vision import event_quests
                    from .tier_rule import compare_tiers, current_reference

                    if not (grant.all_stages and grant.scan_events and grant.sync_role
                            and job.action in ("events", "run") and not job.active and job.tenant.provider == "vmos"):
                        raise HTTPException(403, "Scan comparison unavailable")
                    quest = next((q for q in event_quests(job.tenant.activities, vmos=True)
                                  if q.key == compare_stage_id and (not q.until or q.until > timezone.now())), None)
                    if not quest:
                        raise HTTPException(404, "Stage no longer available")
                    phases = ("events",) if job.action == "events" else ("event_run", "selection")
                    frames = _incidents(scoped).filter(phase__in=phases, created__range=(job.created, job.updated))
                    raw = _retained_jpeg(frames, incident_id)
                    created = frames.values_list("created", flat=True).get(pk=incident_id)
                    if reference_incident_id is None:
                        result = compare_tiers(job.tenant, quest, raw, created)
                        stats = result["comparison"]
                        if job.action == "run" and stats.get("unknown") == "reference_required":
                            selected = current_reference(grant, quest, job_id=job.pk)
                            stats["source_available"] = selected is not None
                            if selected is not None:
                                stats["current_reference"] = selected
                        return result
                    runs = history.exclude(pk=job.pk).filter(action="run", active=False, result="success",
                                                             detail__count=1, detail__done=1)
                    refs = _incidents(runs).filter(phase="selection")
                    sample = _retained_jpeg(refs, reference_incident_id)
                    ref = refs.select_related("job").get(pk=reference_incident_id)
                    taps = [r for r in _selections(ref.decisions) if r["target"] == "$difficulty"]
                    if (len(taps) != 1 or taps[0]["source"] == "rule" or taps[0]["count"] != 1 or len(ref.decisions) > 2
                            or not ref.job.created <= ref.created <= ref.job.updated
                            or refs.filter(job_id=ref.job_id).exclude(pk=ref.pk).exists()):
                        raise HTTPException(404, "No unique difficulty selection")
                    followup = _tier_followup(frames, job, quest.key, incident_id, created)
                    return compare_tiers(job.tenant, quest, raw, created, reference=ref, sample=sample, tap=taps[0],
                                         followup=followup)
                losses = _incidents(scoped).filter(pk=incident_id, phase__in=("results", "loss_return"))
                if job.action == "run" and (phase := losses.values_list("phase", flat=True).first()):
                    return _loss_comparison(history, job, _retained_jpeg(losses, incident_id), phase)
                raw = _retained_jpeg(_incidents(scoped).filter(phase__in=("event_run", "selection")), incident_id)
                quest = catalogue_for(job.tenant).get(job.detail.get("id"))
                if not quest:
                    raise HTTPException(404, "Stage no longer available")
                previous = _incidents(scoped).filter(_has_image(), phase="event_run", pk__lt=incident_id).order_by("-pk")
                return replay_frame(job, quest, raw, previous=previous.values_list("pk", "screenshot")[:MAX_IMAGES])
            finally:
                close_old_connections()

        @service.post("/events/{job_id}/retry/{nonce}", operation_id="retry_test_scan")
        def retry_scan(request: Request, job_id: UUID, nonce: UUID):
            return _mutate(request, _start, None, nonce, "events", job_id)

        @service.post("/events/{nonce}", operation_id="scan_test_events")
        def scan_events(request: Request, nonce: UUID):
            return _mutate(request, _start, None, nonce, "events")

        @service.post("/sync/{nonce}", operation_id="sync_test_role")
        def sync_role(request: Request, nonce: UUID):
            if request.query_params:
                raise HTTPException(400, "Unexpected sync options")
            return _mutate(request, _start, None, nonce, "sync")

        @service.post("/results/{job_id}/return", operation_id="return_test_results",
                      description="Leave existing results on the original phone. Pass the run ID or a closed unclaimed return ID after a version change. Same ID retrieves the same job. Never rent or start a run.")
        def return_results(request: Request, job_id: UUID):
            if request.query_params:
                raise HTTPException(400, "Only the job ID is accepted")
            return _mutate(request, _start, None, uuid5(job_id, "return-results"), "sync", result_from=job_id)

        @service.post("/sync/{job_id}/retry/{nonce}", operation_id="retry_test_transfer",
                      description="Use the original run or event scan UUID to verify the granted role on the original phone without renting, transferring again or starting a run. "
                                  "Only supply checked_job (prior sync UUID) and observed_at (Unix seconds) together after "
                                  "verifying the full transfer completion message and a single OK on two fresh frames of that phone.")
        def retry_transfer(request: Request, job_id: UUID, nonce: UUID, checked_job: UUID | None = None,
                           observed_at: int | None = None,
                           panel_proof: str | None = Body(None, embed=True, description="Optional nonce-bound panel proof from matching lossless operator frames")):
            if "panel_proof" in request.query_params:
                raise HTTPException(400, "Panel proof belongs in the request body")
            return _mutate(request, _start, None, nonce, "sync", job_id, checked_job=checked_job, observed_at=observed_at,
                           panel_proof=panel_proof)

        @service.post("/sync/{job_id}/verify-home/{nonce}", operation_id="verify_test_home",
                      description="Use the original run or event scan UUID after transfer confirmation and a recorded download request. Briefly open and close ADB "
                                  "to read the original phone's home screen without game input. Successful role verification "
                                  "updates the binding and resumes automatic management. Reuse the nonce on retries.")
        def verify_home(request: Request, job_id: UUID, nonce: UUID):
            return dict(_mutate(request, _start, None, nonce, "sync", job_id, home_only=True), home_only=True)

        @service.post("/sync/{job_id}/resume-login/{nonce}", operation_id="resume_test_login",
                      description="After confirmed transfer and download request on the original phone, dismiss recognized login bonus, "
                                  "reward, ticket or notice panels and verify the role at home. Use the original run or event scan UUID. "
                                  "Only supply calendar_proof and observed_at together after independently verifying the login bonus calendar, "
                                  "fixed HUD and one bright TAP on both live frames. Send no images or OCR text. "
                                  "Successful verification resumes automatic management. Reuse the nonce on retries.")
        def resume_login(request: Request, job_id: UUID, nonce: UUID,
                         calendar_proof: str | None = Body(None, embed=True, description="Nonce-bound proof for a verified login bonus calendar only"),
                         observed_at: StrictInt | None = Body(None, embed=True, description="Calendar observation in Unix seconds")):
            if {"calendar_proof", "observed_at"}.intersection(request.query_params):
                raise HTTPException(400, "Calendar evidence belongs in the request body")
            return dict(_mutate(request, _start, None, nonce, "sync", job_id, home_only=True, resume_login=True,
                                calendar_proof=calendar_proof, observed_at=observed_at),
                        resume_login=True)

        @service.post("/runs/{nonce}", operation_id="start_test_run")
        def start(request: Request, nonce: UUID, stage_id: str, rounds: int | None = None,
                  video_probe: bool = False, seek_shortage: bool = False, live_video: bool = False,
                  tier_revisit: bool = False, refill_done_from: UUID | None = None):
            """Start a paid run of 1 to the granted rounds. Defaults to the grant. Reuse its UUID on retries."""
            return _mutate(request, _start, stage_id, nonce, "run", None, rounds,
                           video_probe=video_probe, seek_shortage=seek_shortage, live_video=live_video,
                           tier_revisit=tier_revisit, refill_done_from=refill_done_from)

        @service.post("/runs/{job_id}/retry/{nonce}", operation_id="retry_test_run")
        def retry_run(request: Request, job_id: UUID, nonce: UUID, stage_id: str):
            """Resume automatic management for the granted role and retry one navigation timeout on the same verified idle phone and stage."""
            return _mutate(request, _start, stage_id, nonce, "run", job_id, 1)

        @service.post("/runs/{job_id}/stop", operation_id="stop_test_run")
        def stop(request: Request, job_id: UUID):
            """Stop this grant's specified test job only."""
            return _mutate(request, _stop, job_id)

        @service.post("/runs/{job_id}/resolve", operation_id="resolve_interrupted_test_run",
                      description="Close an interrupted test run, resume management, or reattach the original phone. "
                                  "Only reattach requires device_proof. None of these steps starts a run.")
        def resolve(request: Request, job_id: UUID, step: Literal["close", "resume", "reattach"],
                    device_proof: str | None = Body(None, embed=True, description="64 lowercase hexadecimal digits for reattach only")):
            if (step == "reattach") != (device_proof is not None):
                raise HTTPException(400, "Invalid resolution options")
            return _mutate(request, jobs.resolve_interrupted_test_run, job_id, step, device_proof=device_proof)

    @service.get("/characters", operation_id="list_characters")
    def characters(request: Request):
        """List enabled game characters with their game_id, level and available stamina."""
        close_old_connections()
        try:
            return [{"game_id": str(t.pk), "character": t.display_character,
                     "level": value(t.profile, "level"), "stamina": value(t.profile, "stp"),
                     "capacity": value(t.profile, "capacity")}
                    for t in visible(_admin(request)).filter(enabled=True).only("id", "character", "alias", "profile")]
        finally:
            close_old_connections()

    @service.get("/characters/{game_id}/stages", operation_id="list_stages")
    def stages(request: Request, game_id: UUID):
        """List available stages and stamina costs for a game_id from list_characters."""
        close_old_connections()
        try:
            return [q for q in catalogue(catalogue_for(_game(request, game_id)))
                    if not q["expired"] and not q["unlock"]]
        finally:
            close_old_connections()

    @service.get("/characters/{game_id}/progress", operation_id="get_progress")
    def progress(request: Request, game_id: UUID):
        """Read the latest job_id for get_job_log, stage and completed round count."""
        close_old_connections()
        try:
            t = _game(request, game_id)
            job = t.jobs.only("detail", "action", "active", "result", "updated").first()
            if not job:
                return {"active": False}
            progress = _summary(job)
            progress["phase"] = PHASES.get(progress["phase"], progress["phase"])
            return progress
        finally:
            close_old_connections()

    @service.get("/jobs/{job_id}/log", operation_id="get_job_log")
    def job_log(request: Request, job_id: UUID, inspect_frames: bool = False, metadata_only: bool = False):
        """Read one current or past job by job_id. Includes up to 70 events, 32 incidents and
        10 recent decisions plus earlier retained model calls and crop sources per incident.
        Menu frame_ids and frame_ages_ms are ordered oldest to newest.
        usage_total counts reported Gemini prompt tokens and images (repeated frame IDs include resends).
        Navigation share excludes waits and results. Battle share measures observed time without a model call.
        Graph hit rate uses predictions as denominator. Result replay share excludes waits and
        divides local result replays by those plus Gemini outcome calls. Adaptive hits may overlap graph hits.
        Legacy system1_percent counts replays and local waits out of those plus Gemini calls.
        Cost per NEW tier is null without NEW tiers or when pricing is incomplete.
        Null messages were withheld. Use has_image to find retained images."""
        close_old_connections()
        try:
            jobs = _jobs(request, job_id)
            job = jobs.only("action", "active", "result", "created", "updated", "detail", "options", "stop", "command",
                            "request_key").first()
            if not job:
                raise HTTPException(404, "Unknown job")
            path = ()
            if test and inspect_frames and not metadata_only and job.action == "events":
                grant = _grant(request)
                if grant.all_stages and grant.scan_events:
                    from .replay_frame import scan_sources
                    path = scan_sources(grant.tenant)
            result = _log(job)
            if (test and metadata_only and job.action in ("events", "run")
                    and "worker_version" in result and "memory_start" in job.detail):
                from drapo.trial import trial_evidence
                grant = _grant(request)
                if job.action == "events" and grant.all_stages and grant.scan_events:
                    from .vmos_scan import scan_family
                    allowed = {k: scan_family(q.jp) for k, q in catalogue_for(grant.tenant).items()
                               if q.vmos_event and not q.unlock and not q.expired()}
                    settled = (not job.active and job.result == "success" and not job.stop and not job.command
                               and job.detail.get("scanPartial") is False)
                    result.update(trial_evidence(job.action, job.detail, allowed=allowed, settled=settled))
                elif job.action == "run" and (grant.all_stages or job.detail.get("id") in grant.stage_ids):
                    result.update(trial_evidence(job.action, job.detail))
            if test and job.action == "sync" and isinstance(job.detail, dict) and "resultFrom" in job.detail:
                result.update(_result_status(_grant(request), job))
            recheck = (test and job.action == "sync" and isinstance(job.detail, dict) and "resultFrom" not in job.detail
                       and isinstance(origin := job.detail.get("recheckTransfer"), str)
                       and origin in (grant := _grant(request)).job_ids
                       and _transfer_source(_grant_jobs(grant), origin, "recheckHome" in job.detail))
            if recheck and "recheckHome" in job.detail:
                if matches_home_request(job, True, origin, resume_login=True):
                    from .vmos_panels import LOGIN_CHECKS, LOGIN_PROBES
                    result["resume_login"] = True
                    if valid_calendar_receipt(job.detail.get("calendarReceipt")):
                        result["calendar_checked"] = True
                    probe = job.detail.get("login_probe")
                    if type(probe) is str and probe in LOGIN_PROBES:
                        result["login_probe"] = probe
                        checks = job.detail.get("login_checks")
                        if (type(checks) is dict and checks and checks.keys() <= LOGIN_CHECKS
                                and all(type(value) is bool for value in checks.values())):
                            result["login_checks"] = checks
                elif matches_home_request(job, True, origin):
                    result["home_only"] = True
            if recheck and inspect_frames and not job.active and matches_home_request(job, False, None):
                from .pool import transfer_not_attempted
                receipt = job.detail.get("operatorReceipt")
                if valid_operator_receipt(receipt) and receipt["job"] in grant.job_ids:
                    result["operator_checked"] = True
                message = job.detail.get("message")
                reason = message.removesuffix(" 已暫停管理。") if type(message) is str else ""
                result["transfer_check_reason"] = TRANSFER_CHECK_REASONS.get(reason, "unknown")
                result["transfer_ack"] = "not_attempted" if transfer_not_attempted(job) is True else "unknown"
                if job.result in ("incomplete", "error"):
                    from .transfer_screen import TRANSFER_CHECKS, TRANSFER_PROBES
                    probe = job.detail.get("transfer_probe")
                    if type(probe) is str and probe in TRANSFER_PROBES:
                        result["transfer_probe"] = probe
                    checks = job.detail.get("transfer_checks")
                    if (type(checks) is list and 1 <= len(checks) <= 2
                            and all(type(row) is dict and row and row.keys() <= TRANSFER_CHECKS | {"pair", "fresh"}
                                    and all(type(value) is bool for value in row.values()) for row in checks)):
                        result["transfer_checks"] = checks
            if test and inspect_frames and job.action == "run" and isinstance(job.detail, dict):
                from .plays import MAX_PLAYS, safe_plays
                rows = job.detail.get("plays")
                if isinstance(rows, list):
                    result["plays"] = safe_plays(rows)
                    result["plays_truncated"] = job.detail.get("plays_truncated") is True or len(rows) > MAX_PLAYS
                trace = job.detail.get("reuse_trace")
                if isinstance(trace, list):
                    result["reuse_trace"] = _reuse_trace(trace, result.get("count", 0))
                    result["reuse_truncated"] = job.detail.get("reuse_truncated") is True or len(trace) > len(result["reuse_trace"])
            closed_run = test and inspect_frames and job.action == "run" and not job.active
            if (closed_run and "worker_version" in result and "departure_identity" in job.detail
                    and job.tenant.provider == "vmos" and (departure := departure_report(job))):
                result.update(departure_identity=departure["departure_identity"], departure_seq=departure["departure_seq"])
            if (closed_run and "worker_version" in result and "reward_pair" in job.detail
                    and job.tenant.provider == "vmos" and (reward := reward_report(job))):
                result.update(reward_pair=reward["reward_pair"], reward_seq=reward["reward_seq"])
                if "sampled_pair" in reward:
                    result["sampled_pair"] = reward["sampled_pair"]
                if "reward_caption" in reward:
                    result.update(reward_caption=reward["reward_caption"], reward_samples=reward["reward_samples"])
            if closed_run and "worker_version" in result and result.get("id") and "tierRevisit" in job.detail:
                grant = _grant(request)
                if (grant.tenant.provider == "vmos" and (grant.all_stages or result["id"] in grant.stage_ids)
                        and (report := tier_revisit_report(job))):
                    result.update(tier_revisit=report["status"], tier_revisit_steps=report["steps"])
                    if "stage" in report:
                        result["tier_revisit_stage"] = report["stage"]
            if (closed_run and result.get("count") == 1 and "worker_version" in result
                    and job.result == "incomplete" and result["phase"] == "off"
                    and job.detail.get("workerControl") == "vmos_session_v1"
                    and not job.stop and not job.command and result["id"] and "operatorReceipt" not in job.detail
                    and job.detail.get("refillDone") is True
                    and type(message := job.detail.get("message")) is str
                    and (message in REFILL_STOPS or message in LIVE_VIDEO_STOPS)):
                grant = _grant(request)
                origin = job.detail.get("refillDoneFrom")
                if (grant.tenant.provider == "vmos" and (grant.all_stages or result["id"] in grant.stage_ids)
                        and type(origin) is str and origin in grant.job_ids and origin != str(job.pk)
                        and (source := _grant_jobs(grant).filter(pk=origin, action="run", active=False,
                            detail__id=result["id"], detail__count=1, result="incomplete")
                            .only("request_key", "updated").first())
                        and matches_refill_parent(job, source)):
                    result["refill_stop"] = REFILL_STOPS.get(message, "other")
            if (closed_run and metadata_only and result.get("count") == 1 and "worker_version" in result
                    and job.result in ("success", "incomplete", "stopped", "error")):
                if job.detail.get("workerControl") == "vmos_session_v1":
                    result["worker_control"] = "vmos_session_v1"
                routes = job.detail.get("routes")
                if (type(routes) is dict and type(inputs := routes.get("agentInputs", 0)) is int
                        and 0 <= inputs < 2**31):
                    result["recovery_inputs"] = inputs
                if "retryOf" in job.detail:
                    origin = job.detail["retryOf"]
                    grant = _grant(request)
                    if (type(origin) is str and origin != str(job.pk) and origin in grant.job_ids and result["id"]
                            and _grant_jobs(grant).filter(pk=origin, action="run", active=False, detail__id=result["id"],
                                                          result__in=("success", "incomplete", "stopped", "error"),
                                                          updated__lt=job.created).exists()):
                        result["retry_of"] = origin
                    else:
                        result["retry_unverified"] = True
            if (test and job.action == "run" and not job.active and _matches_run_modes(job, seek_shortage=True)
                    and job.tenant.provider == "vmos"):
                result["seek_shortage"] = True
            if closed_run and not metadata_only and result.get("count") == 1 and job.tenant.provider == "vmos":
                if job.detail.get("outcome_source") in ("paired_caption", "paired_hud"):
                    routes = job.detail.get("routes", {})
                    usage = job.detail.get("usage", {})
                    opposite = "neutral_caption_defeat" if result.get("victories") else "neutral_caption_clear"
                    if (job.result == "success" and not job.stop and not job.command and result.get("done") == 1
                            and result.get("sent", 0) == result.get("verified", 0) > 0 and result.get("victories") in (0, 1)
                            and not {"operatorReceipt", "outcome_unknown"}.intersection(job.detail)
                            and type(routes) is dict and type(inputs := routes.get("agentInputs", 0)) is int and inputs == 0
                            and type(usage) is dict and usage.keys() <= {"0", "1"} and type(row := usage.get("1", {})) is dict
                            and opposite not in row and "neutral_return_reconnect" not in row
                            and not any(k.startswith(("neutral_pair_", "neutral_block_", "neutral_resource_", "gap_pair_",
                                                      "gap_block_", "neutral_clear_shadow", "neutral_local_shadow")) for k in row)):
                        result["outcome_source"] = job.detail["outcome_source"]
                if _matches_run_modes(job, video_probe=True):
                    from .vmos_runtime import valid_video_stats
                    stats = job.detail.get("videoStats")
                    if valid_video_stats(stats):
                        result["video_stats"] = stats
                elif _matches_run_modes(job, live_video=True):
                    from .vmos_runtime import valid_live_video_stats
                    stats = job.detail.get("liveVideoStats")
                    if valid_live_video_stats(stats):
                        result["live_video_stats"] = stats
                        message = job.detail.get("message")
                        if job.result == "incomplete" and type(message) is str and message in LIVE_VIDEO_STOPS:
                            result["live_video_stop"] = LIVE_VIDEO_STOPS[message]
            if closed_run and isinstance(job.detail, dict) and isinstance(usage := job.detail.get("usage"), dict):
                if result.get("count") == 1:
                    result.update(_counts(usage.get("1"), ("neutral_request_ms", "neutral_frame_ms")))
                    if _counts(usage.get("1"), ("neutral_return_reconnect",)).get("neutral_return_reconnect") == 1:
                        result["neutral_return_reconnect"] = True
                    row = usage.get("1")
                    if type(row) is dict and usage.keys() <= {"0", "1"}:
                        hand = {k: v for k, v in row.items() if k.startswith("caption_hand_")}
                        if ("caption_hand_changed" in hand and hand.keys() <= set(CAPTION_HAND_KEYS)
                                and all(type(v) is int and 1 <= v <= 1024 for v in hand.values())
                                and sum(v for k, v in hand.items() if k != "caption_hand_changed") <= hand["caption_hand_changed"]):
                            result["usage"]["1"].update(hand)
                    routes = job.detail.get("routes", {})
                    verified_unknown = (type(row) is dict and usage.keys() <= {"0", "1"} and result["result"] == "success"
                                        and result.get("done") == 1 and result.get("sent", 0) == result.get("verified", 0) > 0
                                        and result.get("outcome_unknown") is True and result.get("victories") == 0
                                        and "operatorReceipt" not in job.detail and type(routes) is dict
                                        and type(inputs := routes.get("agentInputs", 0)) is int and inputs == 0)
                    if (verified_unknown and any(k.startswith("tier_return_") for k in row)
                            and job.tenant.provider == "vmos" and not job.stop and not job.command
                            and "outcome_source" not in job.detail):
                        from .tier_prefix import RETURN_MATCHES
                        from .tier_rule import SELECTED_COUNTERS
                        match = _neutral_mark(row, "tier_return_", RETURN_MATCHES)
                        counter = _neutral_mark(row, "tier_counter_", SELECTED_COUNTERS)
                        if match and counter:
                            result["usage"]["1"].update({"tier_return_" + match: 1, "tier_counter_" + counter: 1})
                    if verified_unknown and "neutral_return_reconnect" not in row:
                        if ("late_caption_source" in job.detail and "worker_version" in result
                                and job.tenant.provider == "vmos" and (report := late_caption_report(job))):
                            result.update(report)
                        if ("outcome_source" not in job.detail and result["usage"]["1"].get("clear_gaps") == 1
                                and {k for k in row if k.startswith("pre_gap_")} == set(PRE_GAP_KEYS)):
                            pre = _counts(row, PRE_GAP_KEYS)
                            if len(pre) == 2 and pre["pre_gap_pair"] <= 4 and pre["pre_gap_ticket"] <= 1:
                                result["usage"]["1"].update(pre)
                        if _neutral_mark(row, "neutral_caption_", NEUTRAL_CAPTIONS) == "gap_before_review":
                            flags = _counts(row, GAP_OBSERVATION_KEYS)
                            if (len(flags) == 3 and flags["gap_fresh_peer"] <= flags["gap_same_pair"]
                                    <= flags["gap_had_candidate"] <= 1):
                                result["usage"]["1"].update(flags)
                        if any(k.startswith(("gap_pair_", "gap_block_")) for k in row):
                            label = _neutral_mark(row, "gap_pair_", NEUTRAL_PAIRS)
                            block = _neutral_mark(row, "gap_block_", NEUTRAL_PAIR_BLOCKS)
                            if (label and not any(k.startswith(("neutral_pair_", "neutral_block_")) for k in row)
                                    and all(type(row.get(k)) is int and row[k] == 1 for k in ("clear_gaps", "neutral_play_gap"))
                                    and not {"neutral_clear_shadow", "neutral_local_shadow"}.intersection(row)
                                    and not {"neutral_caption_clear", "neutral_caption_defeat"} <= row.keys()
                                    and not (label == "clear" and "neutral_caption_defeat" in row
                                             or label == "defeat" and "neutral_caption_clear" in row)
                                    and (not any(k.startswith("gap_block_") for k in row) or label == "blocked" and block)):
                                result["gap_pair"] = label
                                if block:
                                    result["gap_block"] = block
                        elif label := _neutral_mark(row, "neutral_pair_", NEUTRAL_PAIRS):
                            result["neutral_pair"] = label
                            if label == "blocked" and (block := _neutral_mark(row, "neutral_block_", NEUTRAL_PAIR_BLOCKS)):
                                result["neutral_block"] = block
                                if (block in NEUTRAL_RESOURCE_BLOCKS
                                        and (tag := _neutral_mark(row, "neutral_resource_", NEUTRAL_RESOURCES))):
                                    result["neutral_resource"] = tag
                                if (type(row.get("neutral_independent_clear")) is int and row["neutral_independent_clear"] == 1
                                        and job.tenant.provider == "vmos" and not job.stop and not job.command
                                        and "outcome_source" not in job.detail and verified_plays(job.detail)
                                        and independent_clear_row(row, block)):
                                    result["usage"]["1"]["neutral_independent_clear"] = 1
                steps = _counts(usage.get("1"), ("neutral_from_x", "neutral_from_y", "neutral_to_x", "neutral_to_y",
                                                  "neutral_next_seq", "neutral_next_sent", "neutral_next_returned"))
                if (result.get("count") == 1 and len(steps) == 7 and steps["neutral_next_sent"] == 1
                        and steps["neutral_next_returned"] <= 1 and steps["neutral_next_seq"] >= 2
                        and max(steps["neutral_from_x"], steps["neutral_to_x"]) < 540
                        and max(steps["neutral_from_y"], steps["neutral_to_y"]) < 1200):
                    result["neutral_next_receipt"] = dict(
                        from_x=steps["neutral_from_x"], from_y=steps["neutral_from_y"],
                        to_x=steps["neutral_to_x"], to_y=steps["neutral_to_y"],
                        ack_seq=steps["neutral_next_seq"], returned=bool(steps["neutral_next_returned"]))
                labels = _counts(usage.get("1"), ("neutral_caption_" + name for name in NEUTRAL_CAPTIONS))
                if len(labels) == 1 and next(iter(labels.values())) == 1:
                    result["neutral_caption"] = next(iter(labels)).removeprefix("neutral_caption_")
                    unknown_clear = (result["neutral_caption"] == "clear" and result.get("count") == 1
                                     and result.get("outcome_unknown") is True and result.get("victories") == 0)
                    clear = unknown_clear and result["result"] == "success" and result.get("done") == 1
                    shadows = _counts(usage["1"], ("neutral_clear_shadow", "neutral_local_shadow"))
                    if unknown_clear:
                        local = _counts(usage["1"], ("neutral_local_reject_" + name for name in NEUTRAL_LOCAL_REJECTIONS))
                        if (clear and result.get("sent", 0) == result.get("verified", 0) > 0
                                and shadows.get("neutral_local_shadow") == 1 and not local):
                            result["neutral_local_shadow"] = True
                        elif ("neutral_local_shadow" not in usage["1"] and len(local) == 1
                              and next(iter(local.values())) == 1):
                            result["neutral_local_rejection"] = next(iter(local)).removeprefix("neutral_local_reject_")
                    if clear and shadows.get("neutral_clear_shadow") == 1:
                        result["neutral_clear_shadow"] = True
                    elif (result["neutral_caption"] in ("clear", "defeat") and result.get("count") == 1
                          and result.get("outcome_unknown") and result.get("victories") == 0):
                        reasons = _counts(usage["1"], ("neutral_reject_" + name for name in NEUTRAL_REJECTIONS))
                        if len(reasons) == 1 and next(iter(reasons.values())) == 1:
                            result["neutral_rejection"] = next(iter(reasons)).removeprefix("neutral_reject_")
                    for name in ("neutral_review_gap", "neutral_play_gap", "neutral_caption_sensitive"):
                        flag = usage["1"].get(name)
                        if type(flag) is int and flag in (0, 1):
                            result[name] = bool(flag)
                    if result.get("count") == 1 and result["neutral_caption"] in ("clear", "defeat"):
                        row = usage["1"]
                        if (result["result"] == "success" and result.get("done") == 1
                                and result.get("outcome_unknown") is True and result.get("victories") == 0
                                and result.get("sent", 0) == result.get("verified", 0) > 0
                                and "neutral_clear_shadow" not in row and "neutral_local_shadow" not in row):
                            kinds = [k for k in NEUTRAL_PRIVATE_KINDS if "neutral_private_" + k in row]
                            if len(kinds) == 1 and type(mark := row["neutral_private_" + kinds[0]]) is int and mark == 1:
                                result["neutral_private_kind"] = kinds[0]
                                hud = row.get("neutral_private_hud")
                                if type(hud) is int and hud in (0, 1):
                                    result["neutral_private_hud"] = bool(hud)
                        safety = _counts(usage["1"], ("neutral_safety_" + name for name in NEUTRAL_SAFETY))
                        if len(safety) == 1 and next(iter(safety.values())) == 1:
                            result["neutral_safety"] = next(iter(safety)).removeprefix("neutral_safety_")
                            if (result.get("neutral_clear_shadow") is True and result.get("neutral_play_gap") is False
                                    and result.get("sent", 0) == result.get("verified", 0) > 0
                                    and result["neutral_safety"] in ("safe", "hud_unreadable")
                                    and _counts(usage["1"], ("neutral_clear_qualified",)).get("neutral_clear_qualified") == 1):
                                result["neutral_clear_qualified"] = True
            if closed_run and (caption := _captions(jobs).only("decisions").first()):
                result["caption_id"] = caption.pk
                result["caption_gap"] = caption.decisions == [{"gap": True}]
            stamina = closed_run and _grant(request).sync_role
            return {**result, **_history(jobs, inspect_frames=test and inspect_frames, metadata_only=metadata_only,
                                         scan=job.action == "events",
                                         path=path, created=job.created, stamina=stamina, closed_run=closed_run)}
        finally:
            close_old_connections()

    @service.get("/jobs/{job_id}/incidents/{incident_id}", operation_id="get_job_screenshot")
    def screenshot(request: Request, job_id: UUID, incident_id: int = Path(ge=1, le=2**63 - 1)):
        """Read a retained diagnostic screenshot using job_id and incident_id from get_job_log.
        The image may include the player name and status bar."""
        close_old_connections()
        try:
            jobs = _jobs(request, job_id)
            incidents = _incidents(jobs)
            raw = _retained_jpeg((incidents | _captions(jobs)) if test else incidents.exclude(phase="selection"), incident_id)
            return ImageContent(type="image", mimeType="image/jpeg", data=b64encode(raw).decode("ascii"))
        finally:
            close_old_connections()

    return service


class _DrapoMCP(FastApiMCP):
    async def _execute_api_tool(self, client, tool_name, arguments, operation_map, http_request_info=None):
        if tool_name not in self.allowed:
            raise ValueError("Invalid tool")
        expected = {p["name"] for p in operation_map[tool_name]["parameters"]}
        expected.difference_update({"rounds", "calendar_job_id", "login_job_id", "inspect_frames", "metadata_only",
                                    "inspect_outcome", "inspect_tiers", "inspect_tier_identity",
                                    "inspect_template", "video_probe", "seek_shortage", "live_video", "tier_revisit",
                                    "refill_done_from", "evidence",
                                    "compare_stage_id", "reference_incident_id", "checked_job", "observed_at"} - arguments.keys())
        if tool_name == "resolve_interrupted_test_run" and arguments.get("step") == "reattach":
            expected.add("device_proof")
        if tool_name == "retry_test_transfer" and "panel_proof" in arguments and {"checked_job", "observed_at"} <= arguments.keys():
            expected.add("panel_proof")
        if tool_name == "resume_test_login" and {"calendar_proof", "observed_at"}.intersection(arguments):
            expected.update(("calendar_proof", "observed_at"))
        if set(arguments) != expected:
            raise ValueError("Invalid tool arguments")
        arguments = arguments.copy()
        for key, value in arguments.items():
            if key == "compare_stage_id":
                if not isinstance(value, str) or not re.fullmatch(r"scan-[a-f0-9]{24}", value):
                    raise ValueError("Invalid comparison stage")
            elif key == "stage_id":
                if not isinstance(value, str):
                    raise ValueError("Invalid stage ID")
            elif key == "rounds":
                if type(value) is not int or not 1 <= value <= 10:
                    raise ValueError("Invalid round count")
            elif key in ("inspect_frames", "metadata_only", "inspect_outcome", "inspect_tiers", "inspect_template", "inspect_tier_identity",
                         "video_probe", "seek_shortage", "live_video", "tier_revisit"):
                if type(value) is not bool:
                    raise ValueError("Invalid frame option")
            elif key == "evidence":
                if value not in ("grant", "latest"):
                    raise ValueError("Invalid evidence scope")
            elif key == "step":
                if tool_name != "resolve_interrupted_test_run" or value not in ("close", "resume", "reattach"):
                    raise ValueError("Invalid resolution step")
            elif key == "device_proof":
                if type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}", value):
                    raise ValueError("Invalid device proof")
            elif key in ("panel_proof", "calendar_proof"):
                if not jobs.valid_panel_proof(value):
                    raise ValueError("Invalid panel proof")
            elif key in ("incident_id", "reference_incident_id", "observed_at"):
                if type(value) is not int or not 1 <= value < 2**63:
                    raise ValueError("Invalid observation time" if key == "observed_at" else "Invalid incident ID")
            else:
                try:
                    arguments[key] = str(UUID(value))
                except (ValueError, TypeError, AttributeError):
                    raise ValueError("Invalid ID") from None
        result = await super()._execute_api_tool(client, tool_name, arguments, operation_map, http_request_info)
        if tool_name == "get_job_screenshot":
            return [ImageContent.model_validate_json(result[0].text)]
        return result


def build(*, test=False):
    service = tools(test=test)
    allowed = TEST_TOOLS if test else READ_TOOLS
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=service, raise_app_exceptions=False),
                               trust_env=False, base_url="http://drapo.internal", timeout=10)
    adapter = _DrapoMCP(service, http_client=client, name="Drapo", include_operations=list(allowed),
                       headers=["authorization"])
    adapter.allowed = allowed
    if {t.name for t in adapter.tools} != set(allowed):
        raise RuntimeError("Unexpected MCP tool list")
    return adapter, client


class MCPResponse(Response):
    def __init__(self, server):
        super().__init__()
        self.server = server

    async def __call__(self, scope, receive, send):
        settings_for_transport = TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=[settings.ORIGIN_HOST],
            allowed_origins=[settings.ORIGIN],
        )
        manager = StreamableHTTPSessionManager(
            app=self.server, stateless=True, json_response=True,
            security_settings=settings_for_transport, max_request_body_size=96_000,
        )
        async with manager.run():
            await manager.handle_request(scope, receive, send)
