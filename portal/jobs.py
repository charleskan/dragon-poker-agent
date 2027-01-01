from contextlib import suppress
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from queue import Queue
from threading import Lock, Thread, Event
from types import SimpleNamespace
from uuid import UUID, uuid5
import logging
import json
import re
import traceback

from django.conf import settings
from django.db import close_old_connections, connections, transaction
from django.utils import timezone

from drapo.discovery import available
from drapo.semantic import Router
from drapo.quests import CATALOGUE
from drapo.registration import discover, Unrecognized
from drapo.stamina import READER, reader_available
from drapo.trial import (REFILL_DISMISSALS, REFILL_PANEL_ERRORS, REFILL_PRECHECKS, SAMPLED_PAIRS,
                         RETURN_LOCKED_STATES, RETURN_PRE_STATES, RETURN_STATES, revisit_evidence, reward_caption_evidence)
from scripts.dashboard import Panel, exclusive, keep_awake
from scripts.farm import options
from .providers import PROVIDERS
from .provision import SetupError
from . import recovery, play_account, play_store
from .accounts import allowed, audit, tenant_for
from .game import modes, record, stamp, value
from .http import Problem, api
from .identity import Identity
from .models import Job, MasterImage, Tenant
from .plays import MAX_PLAYS, PlayTrace
from .sync import Visit, Snapshot
from .update import PACKS
from .vmos_access import can_link, lease_current

registry = {}
gate = Lock()
closing = False
SINGLE_RUN_MODES = ("videoProbe", "seekShortage", "liveVideo", "tierRevisitCheck", "refillDone")

LEGACY_RETURN_VERSION = "469404378c881d552238caa4b716af92a0ef4d312b1048348b65dbdb38fe3bcf"
RETURN_FAILURE = "未能核實原機結算返回，沒有重送。"

RECOVERY_STATUS = {
    "checking": "已遮去其他區域，正請 Codex 判讀提示",
    "loading": "Codex 判斷仍在載入，稍候再讀",
    "transition": "Codex 判斷正在切換畫面，重新讀取",
    "notice": "Codex 辨認到公告，請在遊戲內查看",
    "maintenance": "Codex 辨認到維護提示，請稍後再試",
    "connection_error": "Codex 辨認到連線錯誤，未按重試",
    "protected": "可能涉及帳號或交易，沒有操作",
    "unknown": "Codex 無法辨認提示，沒有操作",
    "withheld": "未找到適合傳送的提示文字，沒有送出畫面",
    "busy": "其他工作正在使用 Codex，沒有排隊或送出畫面",
    "cancelled": "已取消提示判讀",
    "invalid": "Codex 回覆格式不符，沒有操作",
    "timeout": "Codex 等候逾時，沒有重試",
    "unavailable": "無法透過 codex-proxy 完成判讀，沒有重試",
    "duplicate": "相同提示已處理，不重複請求",
    "blocked": "建議與畫面類別不符，已攔截",
    "proposed": "收到操作建議，正在核對新畫面",
    "target_changed": "按鈕或畫面已改變，未點擊",
    "superseded": "本機已能處理，已放棄舊建議",
    "identity_lost": "角色未通過核對，已停止操作",
    "expired": "回覆超過操作時限，只保留紀錄",
    "ack": "手機已回覆 Agent 操作，正在核對結果",
    "ack_unknown": "沒有收到明確的操作回覆，不重送",
    "unchanged": "點擊後畫面沒有改變，不重送",
    "changed": "提示已變更，正在核對下一頁",
    "resumed": "已重新辨認選單，交回本機引擎",
    "unverified": "尚未核對到操作結果",
    "guide": "已辨認說明畫面，沒有點擊",
    "turn": "Agent 沒有選擇牌位",
    "played": "已核對 Agent 所選的牌已上場",
}


def catalogue_for(t):
    quests = {k: q for k, q in CATALOGUE.items() if not q.event}
    if settings.CLOUD:
        from .cloud_vision import event_quests, vmos_quests
        entries = vmos_quests(t) if t.provider == "vmos" else event_quests(t.activities)
        quests.update((q.key, q) for q in entries)
        return quests
    checked = list(available(t.folder / "scans", t.activities))
    quests.update({q.key: q for q in checked})
    quests.update(
        {
            q.key: q
            for q in discover(t.folder / "activities")
            if not any((q.jp, q.difficulty, q.until) == (c.jp, c.difficulty, c.until) for c in checked)
        }
    )
    return quests


def checked_preferences(runner, profile, scan):
    prefs = runner.tenant.preferences.copy()
    if prefs.get("sp") not in modes(profile):
        prefs["sp"] = "off"
    prior = runner.quests.get(prefs.get("id"))
    if scan is not None and prior and prior.scanned:

        def same(q):
            if prior.vmos_event:
                return (q.jp, q.difficulty) == (prior.jp, prior.difficulty)
            return (q.jp, q.difficulty, q.stp, q.until) == (
                prior.jp,
                prior.difficulty,
                prior.stp,
                prior.until,
            )

        if settings.CLOUD:
            from .cloud_vision import event_quests
            entries = event_quests(scan, vmos=prior.vmos_event)
        else:
            entries = available(runner.tenant.folder / "scans", scan)
        options = [q for q in entries if same(q)]
        if len(options) == 1:
            prefs["id"] = options[0].key
    return prefs


def job_info(job, admin):
    if job is None:
        return None
    keys = (
        "id",
        "count",
        "sp",
        "deckGroup",
        "spGroup",
        "started",
        "phase",
        "done",
        "sent",
        "verified",
        "events",
        "message",
        "seconds",
        "power",
        "victories",
        "outcome_unknown",
        "legacy",
        "hand",
        "field",
        "rank",
        "recovery",
        "target",
        "installNeeded",
        "playStep",
        "transferStep",
        "alreadySent",
        "checkDownload",
        "scanPartial",
    )
    if admin:
        keys += ("usage", "route", "routes", "balanceChangeCents", "scanStage", "activityCount", "tierCount",
                 "runnableTierCount")
    data = {k: job.detail[k] for k in keys if k in job.detail}
    if job.action in ("run", "preview") and "target" not in data and data.get("id") in CATALOGUE:
        q = CATALOGUE[data["id"]]
        data["target"] = q.title + (" · " + q.difficulty if q.event else "")
    result = dict(
        data,
        job=str(job.pk),
        action=job.action,
        active=job.active,
        result=job.result,
        stopping=job.stop,
        updated=job.updated.isoformat(),
    )
    if settings.CLOUD and not admin:
        from .audience import player_job
        return player_job(result)
    return result


def validate_choice(t, data, *, live):
    key = data.get("id")
    count = data.get("count")
    sp = data.get("sp")
    q = catalogue_for(t).get(key) if isinstance(key, str) else None
    if not q or q.unlock or (live and q.expired()):
        raise Problem("所選關卡未開放、未解鎖或已截止。")
    if type(count) != int or not 1 <= count <= t.limit:
        raise Problem(f"輪數需介乎 1 至 {t.limit}。")
    if sp not in modes(t.profile):
        raise Problem("這個角色未確認裝備所需 SP，請先同步角色或選擇只出牌。")
    choice = dict(id=q.key, count=count, sp=sp)
    if t.provider == "vmos":
        for name in ("deckGroup", "spGroup"):
            number = data.get(name)
            if number is not None:
                if type(number) != int or number < 1:
                    raise Problem("主卡組及 SP 裝備組別請填正整數或留空。")
                choice[name] = number
    return choice


def verified_plays(data):
    plays = data.get("plays")
    return (data.get("plays_truncated", False) is False and type(plays) is list
            and type(data.get("sent")) is type(data.get("verified")) is int
            and len(plays) == data["sent"] == data["verified"] > 0
            and all(type(p) is dict and type(p.get("round")) is int and type(p.get("seq")) is int
                    and p["round"] == 1 and p["seq"] == i and p.get("outcome") == "seen_on_field"
                    for i, p in enumerate(plays, 1)))


LATE_CAPTION_KEYS = ("late_caption_source", "late_caption_state")
DEPARTURE_KEYS = ("departure_identity", "departure_seq")
REWARD_KEYS = ("reward_pair", "reward_seq")
REWARD_CAPTION_KEYS = ("reward_caption", "reward_samples")
REWARD_FIELDS = (*REWARD_KEYS, *REWARD_CAPTION_KEYS, "sampled_pair")
REWARD_PAIRS = frozenset(("increased", "unchanged", "conflict", "changed", "unreadable", "single_panel", "no_panel"))


def _scan_receipt(job, runner, keys, name):
    data = job.detail
    if (job.active or job.action != "run" or job.result != "success" or job.stop or job.command
            or type(data) is not dict or data.get("workerControl") != "vmos_session_v1"
            or data.get("phase") != "off" or "operatorReceipt" in data
            or type(data.get("id")) is not str or not re.fullmatch(r"scan-[0-9a-f]{24}", data["id"])
            or any(type(data.get(k)) is not int or data[k] != 1 for k in ("count", "done"))
            or type(data.get("routes")) is not dict or type(data["routes"].get("agentInputs", 0)) is not int
            or data["routes"].get("agentInputs", 0)):
        return
    if runner is None:
        state, seq = (data.get(key) for key in keys)
    else:
        receipt = getattr(runner, name, None)
        if (type(receipt) is not tuple or len(receipt) != 3 or receipt[0] != data["id"]
                or job.options.get("testRun") is not True or runner.job_id != job.pk
                or not runner.execution or runner.execution != job.execution):
            return
        _, state, seq = receipt
    if type(state) is str and type(seq) is int and 0 < seq < 2**53:
        return state, seq


def departure_report(job, runner=None):
    receipt = _scan_receipt(job, runner, DEPARTURE_KEYS, "_departure")
    if receipt and receipt[0] in ("matched", "mismatch", "ambiguous", "unreadable"):
        return dict(departure_identity=receipt[0], departure_seq=receipt[1])


def _reward_unknown(data, state):
    return (state in REWARD_PAIRS
            and data.get("outcome_unknown") is True and "outcome_source" not in data
            and type(data.get("victories", 0)) is int and data.get("victories", 0) == 0)


def reward_report(job, runner=None):
    data = job.detail
    receipt = _scan_receipt(job, runner, REWARD_KEYS, "_reward")
    if not receipt or not verified_plays(data):
        return
    state, seq = receipt
    usage = data.get("usage", {})
    row = usage.get("1", {}) if type(usage) is dict else None
    if (state in REWARD_PAIRS
            and type(row) is dict and usage.keys() <= {"0", "1"} and "neutral_return_reconnect" not in row
            and ("neutral_next_seq" not in row or type(row["neutral_next_seq"]) is int and row["neutral_next_seq"] == seq + 1)):
        report = dict(reward_pair=state, reward_seq=seq)
        if _reward_unknown(data, state) and "victories" in data:
            if runner is None:
                sampled = data.get("sampled_pair")
            else:
                result = getattr(runner, "_sampled_pair", None)
                sampled = result[1] if type(result) is tuple and len(result) == 2 and result[0] is runner._reward else None
            returned = row.get("neutral_next_returned")
            if (type(sampled) is str and sampled in SAMPLED_PAIRS
                    and ("neutral_next_seq" not in row or type(returned) is int and returned == 1)):
                report["sampled_pair"] = sampled
            if state in ("single_panel", "no_panel"):
                return report
            if runner is None:
                caption, samples = (data.get(key) for key in REWARD_CAPTION_KEYS)
            else:
                shadow = getattr(runner, "_reward_caption", None)
                if type(shadow) is not tuple or len(shadow) != 3 or shadow[0] != runner._reward:
                    return report
                _, caption, samples = shadow
            if reward_caption_evidence(caption, samples):
                report.update(reward_caption=caption, reward_samples=samples)
        return report


def _read_reward_caption(runner, samples):
    from time import monotonic
    from .vmos_panels import caption_views

    if samples is None:
        return "no_anchor", 0
    size = len(samples)
    if size < 2:
        return "short", size
    try:
        deadline = monotonic() + 12
        if (until := getattr(runner, "worker_until", None)) is not None:
            deadline = min(deadline, until - 10)
        words = set()
        previous = pair = None
        for sample in samples:
            matched = None
            for index, band in enumerate(sample):
                if runner.stop.is_set() or runner.finish.is_set() or monotonic() + 4 >= deadline:
                    return "error", size
                a, b = caption_views(band, strict=True, exact=True)
                words.update(word for word in (a, b) if word != "unknown")
                if len(words) > 1:
                    return "conflict", size
                if a == b and (a in ("DUNGEONCLEAR", "QUESTCLEAR") if index == 0 else a == "defeat"):
                    matched = a
            if matched and matched == previous:
                pair = "defeat_pair" if matched == "defeat" else "clear_pair"
            previous = matched
        return pair or ("single" if words else "none"), size
    except Exception:
        return "error", size


def _reward_pair(before, current):
    from .vmos_panels import reward_evidence, reward_panel

    panels = reward_panel(before), reward_panel(current)
    if not all(panels):
        return "single_panel" if any(panels) else "no_panel"
    values = []
    for image in (before, current):
        evidence = reward_evidence(image)
        xp, gold = evidence.get("xp_delta"), evidence.get("gold_delta")
        if (evidence.get("panel") is not True or evidence.get("complete") is not True
                or type(xp) is not int or type(gold) is not int):
            return "unreadable"
        values.append((xp, gold))
    if values[0] != values[1]:
        return "changed"
    if min(values[0]) > 0:
        return "increased"
    return "unchanged" if values[0] == (0, 0) else "conflict"


def late_caption_report(job, runner=None):
    data = job.detail
    if (job.active or job.action != "run" or job.result != "success" or job.stop or job.command
            or type(data) is not dict or data.get("workerControl") != "vmos_session_v1"
            or data.get("phase") != "off" or data.get("outcome_unknown") is not True
            or any(type(data.get(k)) is not int or data[k] != v for k, v in (("done", 1), ("count", 1), ("victories", 0)))
            or "operatorReceipt" in data or "outcome_source" in data or not verified_plays(data)):
        return
    usage, routes = data.get("usage"), data.get("routes")
    row = usage.get("1") if type(usage) is dict else None
    if (type(row) is not dict or not usage.keys() <= {"0", "1"} or type(routes) is not dict
            or {k for k in row if k.startswith("neutral_caption_")} != {"neutral_caption_no_play"}
            or type(row["neutral_caption_no_play"]) is not int or row["neutral_caption_no_play"] != 1
            or "neutral_return_reconnect" in row or "neutral_next_seq" in row
            or any(type(n) is not int or n for n in (routes.get("agentInputs", 0),
                   routes.get("neutral_next_sent", 0), row.get("neutral_next_sent", 0)))):
        return
    if runner is None:
        source, state = (data.get(key) for key in LATE_CAPTION_KEYS)
    else:
        receipt = getattr(runner, "_late_caption", None)
        if (type(receipt) is not tuple or len(receipt) != 2 or job.options.get("testRun") is not True
                or runner.job_id != job.pk or runner.execution != job.execution):
            return
        source, state = receipt
    if (type(source) is int and source in (1, 2) and type(state) is int and 0 <= state <= 4
            and (source == 1 or type(row.get("clear_gaps")) is int and row["clear_gaps"] >= 1)):
        return dict(late_caption_source=source, late_caption_state=state)


def tier_revisit_report(job, runner=None):
    data = job.detail
    if (job.active or job.action != "run" or job.result not in ("success", "incomplete", "error", "stopped")
            or type(data) is not dict or type(data.get("count")) is not int or data["count"] != 1):
        return
    report = data.get("tierRevisit") if runner is None else getattr(runner, "tier_revisit", None)
    if type(report) is not dict or report.keys() - {"status", "steps", "stage"}:
        return
    status, steps = report.get("status"), report.get("steps")
    stage = report.get("stage") if runner is None else getattr(runner, "tier_revisit_stage", None)
    if not revisit_evidence(status, steps) or not matches_revisit_request(job, True):
        return
    if runner is not None and (getattr(runner, "tier_revisit_enabled", False) is not True
                               or getattr(runner, "tier_preflight", False) is not True
                               or runner.job_id != job.pk or runner.execution != job.execution):
        return
    if status == "advanced":
        usage, routes = data.get("usage"), data.get("routes", {})
        row = usage.get("1") if type(usage) is dict else None
        pair = {"tier_counter_readable", "tier_return_matched" if steps == 2 else "tier_return_matched_switch"}
        if (job.result != "success" or job.stop or job.command or data.get("workerControl") != "vmos_session_v1"
                or data.get("phase") != "off" or data.get("outcome_unknown") is not True
                or "operatorReceipt" in data or "outcome_source" in data or not verified_plays(data)
                or type(data.get("done")) is not int or data["done"] != 1
                or type(data.get("victories")) is not int or data["victories"] != 0
                or type(routes) is not dict or type(routes.get("agentInputs", 0)) is not int or routes.get("agentInputs")
                or type(row) is not dict or not usage.keys() <= {"0", "1"}
                or {k for k in row if k.startswith(("tier_counter_", "tier_return_"))} != pair
                or any(type(row[k]) is not int or row[k] != 1 for k in pair)
                or any(k.startswith(("neutral_pair_", "gap_pair_", "neutral_block_", "gap_block_"))
                       and k.endswith(("_defeat", "_conflict", "_direction", "_hard")) for k in row)
                or {"neutral_caption_defeat", "neutral_reject_conflict", "neutral_reject_direction"}.intersection(row)
                or runner is not None and getattr(runner, "_tier_revisit_reviewed", None) != (
                    getattr(runner, "_worker_session", None), data.get("id"), steps)):
            if runner is None:
                return
            status, stage = "uncertain", "finish"
    return revisit_evidence(status, steps, stage)


def independent_clear_row(row, block):
    from .screen_log import NEUTRAL_CAPTIONS, NEUTRAL_RESOURCE_BLOCKS

    if (type(row.get("neutral_caption_clear")) is not int or row["neutral_caption_clear"] != 1
            or any("neutral_caption_" + k in row for k in NEUTRAL_CAPTIONS if k != "clear")
            or "neutral_reject_conflict" in row or "neutral_reject_direction" in row):
        return False
    keys = [k for k in row if k.startswith("neutral_resource_")]
    if block in ("numbers", "symbol", "mixed"):
        return not keys
    return (block in NEUTRAL_RESOURCE_BLOCKS and len(keys) == 1
            and keys[0] in ("neutral_resource_position", "neutral_resource_token")
            and type(row[keys[0]]) is int and row[keys[0]] == 1)


class Runner(Panel):
    def __init__(self, tenant, action, allow_resource=False, allow_restart=False, allow_codex=False):
        self.tenant = tenant
        self.action = action
        self.allow_resource = allow_resource
        self.allow_restart = allow_restart
        self.updates = Queue()
        self.profile = tenant.profile
        self.activities = None
        self.new_identity = None
        self.ready = Event()
        self.store_requested = Event()
        self.play_resume = Event()
        self.router = Router(notify=self.routed)
        super().__init__(self.enqueue, root=tenant.folder / "dashboard")
        self.allow_codex = (
            allow_codex
            and settings.LOCAL
            and not settings.TESTING
            and action in ("sync", "events", "run")
        )
        self.quests = catalogue_for(tenant)
        self.device = tenant.phone_state.copy()

    def routed(self, cue, decision, facts):
        summary = {
            "cue": cue,
            "handler": decision.handler,
            "source": decision.origin,
            **facts,
        }
        self.current["route"] = summary
        self.current["routes"] = self.router.counts
        if self.log:
            print(json.dumps(dict(utc=stamp(), route=summary)), file=self.log)
        self.update()

    def configure_agent(self, job, choice, control, limit):
        if self.allow_codex:
            self.router.agent = recovery.Agent(
                self.tenant.folder / "recovery",
                job.pk,
                self.action,
                limit=limit,
                control=control,
                report=self.agent_status,
                cancelled=lambda: self.stop.is_set() or self.finish.is_set(),
                context={
                    "quest": choice["id"] if self.action == "run" else None,
                    "strategy": choice["sp"],
                    "limit": limit,
                },
            )

    def agent_status(self, status):
        if status == "checking":
            self.router.counts["codex"] = self.router.agent.calls
        if status == "ack":
            self.router.counts["agentInputs"] = self.router.counts.get("agentInputs", 0) + 1
        self.current["routes"] = self.router.counts
        self.current["recovery"] = status
        self.update(RECOVERY_STATUS[status], tone="good" if status in ("played", "resumed") else "warn")

    def preview(self, key):
        if settings.CLOUD:
            from .cloud_vision import preview
            return preview(self.tenant, self.quests[key])
        from drapo.quests import preview_steps, select_route, read
        from drapo.route import known_route
        from drapo.window import FrameWindow
        from time import monotonic

        quest = self.quests[key]
        route = select_route(known_route("private/pve", "local"), key, preview=True, entry=quest)
        self.router.window = FrameWindow.menu()
        for i, (name, cost) in enumerate(preview_steps(route)):
            if self.stop.is_set():
                return "stopped", "離線檢查已取消"
            im = read(route.samples[name])
            now = monotonic()
            self.router.window.push(im, at=now, received=now, number=i, sequence=0, cue=name)
            if self.router.decide(name).handler == "recovery":
                return "incomplete", "畫面分類不一致，沒有開機。"
            self.update("辨認到 " + self.page_name(name), phase="preview", tone="good")
            if not cost:
                self.update("樣本顯示紅色費用，實跑時再核對體力", tone="warn")
            self.stop.wait(0.19)
        if self.stop.is_set():
            return "stopped", "離線檢查已取消"
        return (
            "success",
            (
                "離線核對至難度清單，出發頁會在實跑時另行核對。"
                if quest.scanned
                else "已核對整條選單路線，沒有開機或出牌"
            ),
        )

    def update(self, line="", *, phase=None, tone="normal"):
        if self.current and self.action in ("run", "preview"):
            quest = self.quests[self.current["id"]]
            self.current["target"] = quest.title + (" · " + quest.difficulty if quest.event else "")
        if self.action in ("link", "sync", "events") and phase == "navigate":
            phase = "login"
        if phase and phase not in ("off", "shutdown") and (log := getattr(self, "screen_log", None)):
            log.phase = "menu" if phase == "navigate" else phase
        super().update(line, phase=phase, tone=tone)

    def enqueue(self, msg):
        if msg["type"] in ("progress", "end"):
            summary = msg.get("current") or msg["summary"]
            summary.update(getattr(self, "loadout", {}))
            if log := getattr(self, "screen_log", None):
                summary["usage"] = log.snapshot()
                if getattr(self, "play_trace", None) and hasattr(log, "reuse_trace"):
                    summary["reuse_trace"] = list(log.reuse_trace)
                    summary["reuse_truncated"] = log.reuse_truncated
            if msg["type"] == "end" and (log := getattr(self, "screen_log", None)):
                with suppress(Exception):
                    self._finish_reward(log, summary)
                if not log.failed and not self.stop.is_set() and summary["result"] in ("error", "incomplete"):
                    log.failure(summary.get("phase"), "worker_error" if summary["result"] == "error" else "unknown")
                log.remember(None)
            self.updates.put((msg["type"], deepcopy(summary), self.device.copy(), self.profile))

    def page_name(self, name):
        if name in PACKS:
            return f"已確認下載 {name[5:]} MB 遊戲資源，等待首頁"
        if name in ("special", "dungeon"):
            return self.tenant.display_character + (" · 特別活動" if name == "special" else " · 普通地下城")
        return super().page_name(name)

    def power_update(self, kind):
        if kind == "closing":
            self.update("開機未確認，正在關機及核對裝置", phase="shutdown", tone="warn")
        elif kind == "waiting":
            self.update("仍在等待 Clousd 準備手機，沒有重送開機")
        elif kind == "restoring":
            self.update("裝置詳情暫時未列出，繼續查詢已接受的開機工作")
        elif kind == "retry_read":
            self.update("暫時查不到進度，正在重新查詢原有操作", tone="warn")

    def installation(self, needed):
        self.current["installNeeded"] = needed

    def play_step(self, step):
        self.current["playStep"] = step
        self.update(
            play_store.STEPS[step],
            phase="play",
            tone="warn" if step in play_store.ATTENTION else "normal",
        )

    def prepare_play(self, visit, until):
        t = self.tenant

        def check():
            visit.check()
            if (
                self.action != "link"
                or not t.managed_play
                or t.cloud_setup != "assigned"
                or not t.handover.get("submitted")
                or not t.device
                or visit.phone.name != t.device
                or not t.label.startswith("Drapo JP ")
                or self.router.agent
            ):
                raise Unrecognized("未能核對這部專屬手機，沒有繼續登入。")

        check()
        setup = play_store.Installer(
            visit.phone,
            pause=visit.pause,
            check=check,
            report=self.play_step,
            resume=self.play_resume,
            credentials=play_account.load,
        )
        setup.run(until)

    def report(self, **data):
        if trace := getattr(self, "play_trace", None):
            trace.record(self.current, data)
        if (data.get("stopped") or "defeat" in data or "victory" in data or data.get("loss_returned")
                or data.get("play") == "unverified" or "returned" in data and (
                    data["returned"] != "menu" or data.get("outcome_unknown") is not True
                    or type(data.get("results")) is not int or data["results"] != 1)):
            self.neutral_conflict = True
        if "round_start" in data and (log := getattr(self, "screen_log", None)):
            log.start_round(getattr(self, "round_offset", 0) + data["round_start"])
        if self.tenant.pool and data.get("stopped") in {
            "login_unavailable", "session_conflict", "home_unverified", "no_recognized_action",
            "clear_unverified", "unknown_screen", "recovery_unverified",
        }:
            self.pool_conflict = True
        if data.get("stopped") == "recovery_unverified":
            self.reason = "未能確認 Agent 操作的結果，已停止，不會重送。"
            self.update(self.reason, tone="warn")
        if data.get("stopped") == "unknown_screen":
            self.reason = "重讀後仍無法核對畫面，已停止"
            self.update(self.reason, tone="warn")
        if "recovery" in data:
            self.update(
                {"wait": "等候遊戲載入", "stop": "未知畫面，沒有點擊", "rescan": "正在重讀畫面"}.get(
                    data["recovery"], "未確認畫面"
                ),
                tone="warn",
            )
        if data.get("outcome_unknown") and self.current is not None:
            self.current["outcome_unknown"] = True
            self.neutral_returned = data.get("returned") == "menu"
        if data.get("navigation") and data.get("sent") and getattr(self, "screen_log", None):
            self.update()
        if "stamina" in data:
            self.profile = record(
                self.profile, dict(stp=data["stamina"], capacity=data["capacity"]), "device"
            )
        if data.get("page") == "depart" and "stp" in self.profile:
            self.profile = {**self.profile, "stp": dict(self.profile["stp"], beforeBattle=True)}
        if data.get("stopped") == "home_unverified":
            self.reason = "未能核對已登記角色的首頁"
            data.pop("device", None)
            if self.log:
                print(json.dumps(dict(data, utc=stamp())), file=self.log, flush=True)
            self.update(self.reason, tone="warn")
            return
        super().report(**data)

    def _visit_result(self, visit):
        stage = getattr(visit, "scan_stage", None)
        if isinstance(stage, str):
            scan = visit.activities or {}
            tiers = len(scan.get("keys", ()))
            partial = bool(visit.scan_error)
            if self.tenant.provider == "vmos" and "observations" in scan:
                self.current["runnableTierCount"] = tiers
                tiers = sum(len(e["levels"]) for e in scan["observations"])
                partial = partial or stage != "done"
            self.current.update(scanStage=stage, scanPartial=partial,
                                activityCount=len(scan.get("rows", ())), tierCount=tiers)

    def _failure(self, reason):
        log = getattr(self, "screen_log", None)
        if log and not log.failed and not self.stop.is_set():
            phase = self.current.get("scanStage") or self.current["phase"]
            log.failure(phase, reason)

    def _verified_return(self, log):
        current = self.current
        return bool(current and self.neutral_returned is True and not self.neutral_conflict and not self.loss_returned
                    and not getattr(self, "pool_conflict", False) and getattr(self, "operator_receipt", None) is None
                    and not self.router.counts.get("agentInputs") and log is self.screen_log and log.failed is False
                    and log.trace_selection is True and log.round == "1" and set(log.usage) <= {"0", "1"}
                    and log.job_id and log.job_id == self.job_id and log.execution and log.execution == self.execution
                    and all(type(current.get(k)) is int for k in ("count", "done", "sent", "verified"))
                    and type(current.get("victories", 0)) is int and current["sent"] == current["verified"])

    def _tier_precheck(self, log, sample, identity):
        from .tier_prefix import RETURN_MATCHES, match_return
        from .tier_rule import SELECTED_COUNTERS, read_selected_counter

        data = self.current
        if (getattr(self, "tier_preflight", False) is not True or not self._verified_return(log)
                or getattr(self, "vmos_transfer", False) or getattr(self, "upgrade", False)
                or log.tier_veto is not False or log.pair_decision is not None
                or self.pool_closed is not True or self.stop.is_set() or self.finish.is_set()
                or data["count"] != 1 or data["done"] != 1 or data.get("victories", 0) != 0
                or data.get("outcome_unknown") is not True or "outcome_source" in data
                or not verified_plays(data)):
            return
        image, point, prefix, returned = sample
        if (returned is not log._latest or identity.owns(returned) is not True
                or any(k.startswith(("tier_counter_", "tier_return_")) for k in log.usage.get("1", {}))):
            return
        counter = read_selected_counter(image, point)
        entry = match_return(prefix, returned)
        if (type(counter) is str and counter in SELECTED_COUNTERS and type(entry) is str and entry in RETURN_MATCHES
                and not self.stop.is_set() and not self.finish.is_set()):
            log.usage.setdefault("1", {}).update({"tier_counter_" + counter: 1, "tier_return_" + entry: 1})
            visit = getattr(self, "tier_revisit", None)
            session = getattr(self, "_worker_session", None)
            if (type(visit) is dict and visit.get("status") == "advanced" and session
                    and getattr(self, "_tier_revisit_verified", None) == session
                    and log.pair_source is None and not log._pending_selections and not log._return_pending
                    and log._neutral_caption is None and log._pair_review is None and not log._opposed
                    and counter == "readable" and (entry, visit.get("steps")) in (("matched", 2), ("matched_switch", 3))):
                self._tier_revisit_reviewed = session, data["id"], visit["steps"]

    def _paired_result(self, log, verdict):
        from .screen_log import NEUTRAL_RESOURCE_BLOCKS

        decision = getattr(log, "pair_decision", None)
        source = getattr(log, "pair_source", None)
        pair = getattr(log, "paired_caption", None)
        block = getattr(log, "paired_block", None)
        resource = getattr(log, "paired_resource", None)
        if (type(decision) is not str or decision not in ("clear", "defeat")
                or type(pair) is not str or type(source) is not str
                or verdict is not None and (type(verdict) is not str or verdict != decision)
                or not self._verified_return(log) or log.review_outcome is not True
                or getattr(self, "trace_selection", False) is not True or "outcome_source" in self.current
                or type(self.router.counts.get("agentInputs", 0)) is not int
                or getattr(log, "gap_pair", None) is not None or getattr(log, "gap_block", None) is not None):
            return
        if source == "paired_hud":
            if (pair != "blocked" or type(block) is not str or block not in NEUTRAL_RESOURCE_BLOCKS
                    or type(resource) is not str or resource != "aligned"):
                return
        elif source != "paired_caption" or pair != decision or block is not None or resource is not None:
            return
        row = log.usage.get("1", {})
        opposite = "neutral_caption_defeat" if decision == "clear" else "neutral_caption_clear"
        if (opposite not in row and "neutral_return_reconnect" not in row
                and not any(k.startswith(("neutral_pair_", "neutral_block_", "neutral_resource_", "gap_pair_",
                                          "gap_block_", "neutral_clear_shadow", "neutral_local_shadow")) for k in row)):
            return decision, source

    def _neutral_shadows(self, log, verdict):
        row = log.usage.get("1", {})
        injected = "neutral_independent_clear" in row
        row.pop("neutral_independent_clear", None)
        if not self._verified_return(log) or verdict is not None and (type(verdict) is not str or verdict != "clear"):
            return None, None
        local = (all(type(row.get(k)) is int and row[k] == 1 for k in ("neutral_clear_local", "neutral_caption_clear"))
                 and "neutral_caption_defeat" not in row and not any(k.startswith("neutral_local_reject_") for k in row))
        from .screen_log import NEUTRAL_PAIRS, NEUTRAL_PAIR_BLOCKS, NEUTRAL_RESOURCE_BLOCKS, NEUTRAL_RESOURCES
        prefix = "neutral"
        pair = getattr(log, "paired_caption", None)
        block = getattr(log, "paired_block", None)
        no_pair_keys = not any(k.startswith(("neutral_pair_", "neutral_block_", "gap_pair_", "gap_block_")) for k in row)
        if (pair is None and block is None and verdict is None and not local and no_pair_keys
                and all(type(row.get(k)) is int and row[k] == 1 for k in ("clear_gaps", "neutral_play_gap"))):
            prefix = "gap"
            pair = getattr(log, "gap_pair", None)
            block = getattr(log, "gap_block", None)
        if (type(pair) is not str or pair not in NEUTRAL_PAIRS or log.review_outcome is not True
                or "neutral_return_reconnect" in row or {"neutral_caption_clear", "neutral_caption_defeat"} <= row.keys()):
            return row if local else None, None
        if (pair == "defeat" and (verdict == "clear" or "neutral_caption_clear" in row)
                or pair == "clear" and "neutral_caption_defeat" in row):
            pair = "conflict"
        diagnostics = {prefix + "_pair_" + pair: 1}
        if (pair == "blocked" and type(block) is str and block in NEUTRAL_PAIR_BLOCKS
                and not any(k.startswith(prefix + "_block_") for k in row)):
            diagnostics[prefix + "_block_" + block] = 1
            if (prefix == "neutral" and no_pair_keys
                    and getattr(log, "gap_pair", None) is None and getattr(log, "gap_block", None) is None
                    and not any(k.startswith("neutral_resource_") for k in row)):
                resource = getattr(log, "paired_resource", None)
                if block in NEUTRAL_RESOURCE_BLOCKS and type(resource) is str and resource in NEUTRAL_RESOURCES:
                    diagnostics["neutral_resource_" + resource] = 1
                if (not injected and getattr(log, "independent_clear", None) is True
                        and log.pair_decision is None and log.pair_source is None and log.tier_veto is False
                        and getattr(self, "pool_closed", False) is True and verified_plays(self.current)
                        and self.trace_selection is True and "outcome_source" not in self.current
                        and type(self.router.counts.get("agentInputs", 0)) is int
                        and (resource is None or block in NEUTRAL_RESOURCE_BLOCKS)
                        and independent_clear_row(row | diagnostics, block)):
                    diagnostics["neutral_independent_clear"] = 1
        return row if local else None, diagnostics

    def _review_departure(self, args, completed):
        from .vmos_route import departure_identity

        route, log = args.visual_route, args.screen_log
        sample, route.departure = route.departure, None
        if (sample is None or type(completed) is not int or completed != 1
                or route.quest is not args.quest_entry or route.identity is not args.identity
                or log is not self.screen_log or log is not route.screen_log or log.round != "1"
                or not log.job_id or log.job_id != self.job_id or not log.execution or log.execution != self.execution
                or self.current.get("id") != args.quest or args.quest != route.quest.key
                or self.stop.is_set() or self.finish.is_set() or self.router.counts.get("agentInputs")
                or getattr(self, "pool_closed", False) is not True or getattr(self, "pool_conflict", False)):
            return
        seq, header = sample
        self._departure = args.quest, departure_identity(self.tenant, route.quest, header), seq

    def _reward_frames(self, args, completed):
        route, log = args.visual_route, args.screen_log
        sample, route.reward_frames = getattr(route, "reward_frames", None), None
        if (sample is None or type(completed) is not int or completed != 1 or not self._verified_return(log)
                or log is not route.screen_log or log.review_outcome is not True or not verified_plays(self.current)
                or route.quest is not args.quest_entry or route.identity is not args.identity
                or self.current.get("id") != args.quest or args.quest != route.quest.key
                or self.current["count"] != 1 or self.current["done"] != 1 or self.stop.is_set() or self.finish.is_set()
                or getattr(self, "pool_closed", False) is not True):
            return
        return sample

    def _finish_reward(self, log, summary):
        from time import monotonic

        window, log.reward_window = log.reward_window, None
        if (not self._reward or self._reward[0] != summary["id"]
                or summary["result"] != "success" or summary.get("phase") != "off"
                or not _reward_unknown(summary, self._reward[1]) or not verified_plays(summary)
                or self.pool_closed is not True or self.stop.is_set() or self.finish.is_set()):
            return
        _, state, seq = self._reward
        if window is not None and window[0] == seq and state not in ("single_panel", "no_panel"):
            self._reward_caption = self._reward, *_read_reward_caption(self, window[1])
        until = getattr(self, "worker_until", None)
        pair_budget = 2 * (4 + 4 + 8)
        take = getattr(log, "take_result_pair", None)
        if (callable(take) and getattr(self, "_sampled_pair", None) is None
                and not self.stop.is_set() and not self.finish.is_set()
                and (until is None or monotonic() + pair_budget < until - 10)):
            sampled = take(seq)
            if type(sampled) is str and sampled in SAMPLED_PAIRS:
                self._sampled_pair = self._reward, sampled

    def live(self, key, count, sp, when):
        if settings.TESTING:
            raise RuntimeError("No network in test mode")
        t = self.tenant
        identity = Identity(t.signature) if t.signature else None
        if t.provider == "vmos":
            from .vmos_route import V08Identity
            identity = V08Identity(t.signature) if t.signature else None
        creating = bool(t.pool) or self.action == "link" and (t.cloud_setup or t.vmos_setup) in ("new", "locate")
        self.leg_count = count
        self.loss_returned = False
        self.neutral_returned = False
        self.neutral_conflict = False
        self._late_caption = None
        self._departure = None
        self._reward = None
        self._reward_caption = None
        self._sampled_pair = None
        if (not t.device and not creating) or not t.label:
            raise RuntimeError("Missing handset")
        lock = Path("private/farm.lock") if t.original else t.folder / "phone.lock"
        with exclusive(lock):
            provider = PROVIDERS[t.provider](t, self)
            if self.action == "refresh":
                return provider.refresh()
            if not reader_available(READER):
                raise RuntimeError("Local Vision reader missing")
            args = options(count, sp)
            if trace := getattr(self, "play_trace", None):
                trace.team = args.team
            if t.provider == "vmos" and settings.CLOUD:
                from .screen_log import ScreenLog
                self.screen_log = args.screen_log = ScreenLog(self.job_id, self.execution)
                self.screen_log.trace_selection = getattr(self, "trace_selection", False)
                self.screen_log.review_outcome = self.action == "run" and count == 1 and getattr(self, "round_offset", 0) == 0
                if (self.screen_log.review_outcome and self.screen_log.trace_selection is True
                        and getattr(self, "seek_shortage", False) is True):
                    self.screen_log.seek_shortage = True
                if getattr(self, "refill_done_from", None):
                    self.screen_log.refill_done_from = self.refill_done_from
                self.screen_log.counts = self.router.counts
                if self.current is not None:
                    self.current["routes"] = self.router.counts
            args.loadout = getattr(self, "loadout", {})
            args.phone_label = t.label
            args.quest = key
            args.quest_entry = self.quests[key]
            args.identity = identity
            args.status = self.status
            args.report = self.report
            args.router = self.router
            args.finish_round = self.finish
            args.limit = 10 + count * 38
            args.seconds = 150 + count * (480 if args.quest_entry.event else 360)
            args.equipped = [] if "spGroup" in args.loadout else [
                s.get("id") for s in (value(self.profile, "sp") or {}).get("slots", [])]
            visit_type = Visit
            if settings.CLOUD:
                from .cloud_visit import CloudVisit
                visit_type = CloudVisit
                if t.provider == "vmos":
                    from .vmos_visit import VmosVisit
                    visit_type = VmosVisit
            snapshot = Snapshot(identity, verified=settings.CLOUD)
            if t.provider == "vmos":
                from .vmos_route import V08Snapshot
                snapshot = V08Snapshot(identity, verified=True)
            visit = None
            if self.action in ("sync", "events", "link"):
                visit = visit_type(
                    identity,
                    self.update,
                    allow_resource=self.allow_resource,
                    allow_restart=self.allow_restart,
                    router=self.router,
                    folder=t.folder / "scans",
                    enrol=self.ready if self.action == "link" else None,
                    cloud_setup=bool(t.cloud_setup) and self.action == "link",
                    installation=self.installation,
                    store_requested=self.store_requested,
                    prepare_play=self.prepare_play if t.managed_play and self.action == "link" else None,
                    character=t.character,
                    events_only=self.action == "events",
                )
                if t.provider == "vmos":
                    visit.runner = self
                args.inspect_account = visit
            else:
                args.snapshot = snapshot
            if settings.CLOUD:
                from .cloud_vision import connect
                visit = connect(self, args, visit)
            logdir = t.folder / "runs"
            logdir.mkdir(mode=0o700, exist_ok=True)
            with keep_awake(), (logdir / (when + ".jsonl")).open("x") as self.log:
                verdict = reviewed = review_log = tier_sample = None
                try:
                    try:
                        completed = provider.run(args, self.stop)
                        if (getattr(self, "tier_preflight", False) is True and self.neutral_returned
                                and self.current is not None and self.current.get("id") == args.quest):
                            with suppress(Exception):
                                tier_sample = args.screen_log.tier_sample()
                    finally:
                        flush = getattr(getattr(args, "screen_log", None), "flush_selections", None)
                        if flush:
                            with suppress(Exception):
                                verdict = flush()
                                if (type(verdict) is str and verdict in ("clear", "defeat")
                                        and self.screen_log.trace_selection is True):
                                    reviewed = self.screen_log.usage.setdefault("1", {})
                                    reviewed["neutral_reject_runner"] = 1
                                review_log = args.screen_log
                            revisit = getattr(self, "tier_revisit", None)
                            if (getattr(self, "pool_conflict", False) and type(revisit) is dict
                                    and revisit.get("status") == "uncertain"):
                                args.screen_log._latest = None
                                args.screen_log.known()
                        if visit:
                            self._visit_result(visit)
                        if self.router.agent:
                            self.router.agent.finish()
                except SetupError as err:
                    self._failure("setup_error")
                    if self.current["phase"] not in ("off", "check"):
                        self.set_device("unknown", self.device.get("balance"))
                    return ("stopped" if self.stop.is_set() else "incomplete"), str(err)
                except Unrecognized as err:
                    from .menus import UnsafeMenu
                    from .vmos_route import NavigationIncomplete
                    self._failure("menu_unverified" if isinstance(err, NavigationIncomplete) else
                                  "protected" if isinstance(err, UnsafeMenu) else "unknown_screen")
                    safe_menu = (isinstance(err, NavigationIncomplete)
                                 and self.current["phase"] == "off" and getattr(self, "pool_closed", False))
                    if t.pool and not self.stop.is_set() and not safe_menu:
                        self.pool_conflict = True
                    if self.current["phase"] != "off":
                        raise
                    if self.stop.is_set():
                        return "stopped", "已停止同步"
                    return "incomplete", str(err)
                except Exception as error:
                    self._failure("worker_error")
                    trace = traceback.extract_tb(error.__traceback__)
                    branch = [
                        f"{Path(row.filename).name}/{row.name}/{row.lineno}"
                        for row in trace
                        if row.filename.endswith(("device.py", "sync.py", "farm.py", "stream.py"))
                    ]
                    print(
                        json.dumps(dict(utc=stamp(), error=type(error).__name__, steps=branch[-5:])),
                        file=self.log,
                        flush=True,
                    )
                    raise
            if getattr(self, "result_from", None):
                if self.stop.is_set():
                    return "stopped", "已停止返回選單"
                if (self.action == "sync" and type(completed) is int and completed == 1
                        and getattr(self, "return_state", None) in ("already_menu", "returned")):
                    return "success", "已核對選單，沒有開始下一局"
                return "incomplete", "未能核對結算返回"
            if visit:
                if self.stop.is_set() or not completed:
                    return "stopped", "已停止同步"
                self.update("已結束裝置操作，正在辨認角色資料")
                try:
                    readings = visit.read()
                except Unrecognized as err:
                    self._failure("profile_unverified")
                    if self.action != "events":
                        return "incomplete", str(err)
                    readings = None
                if self.stop.is_set():
                    return "stopped", "已停止同步"
                if self.action == "link":
                    self.new_identity = visit.identity
                prior = {} if self.new_identity and not t.signature else self.profile
                if readings is not None:
                    self.profile = record(prior, readings, "device", visit.at)
                self.activities = visit.activities
                warning = getattr(visit, "scan_error", "")
                if self.action == "events" and not self.activities:
                    return "incomplete", (warning or "未能核對活動清單。") + "保留上次活動紀錄。"
                note = "已綁定角色，" if self.new_identity else ""
                note += "已同步角色首頁" if readings is not None else "未能讀取首頁數值，保留上次角色資料"
                if t.provider == "vmos" and self.action != "events":
                    return "success", note
                if visit.incomplete:
                    note += "，部分裝備未能讀取，請重新同步"
                elif self.action != "events":
                    note += "、主卡組和 SP 裝備"
                if self.activities and "runnableTierCount" in self.current:
                    note += ("。已記錄 {activityCount} 個活動、{tierCount} 個難度，其中 "
                             "{runnableTierCount} 個可選。").format(**self.current)
                elif self.activities:
                    note += f"。看到 {len(self.activities['rows'])} 個活動，核對到 {len(self.activities['keys'])} 個難度。"
                else:
                    note += "。保留上次活動紀錄。"
                note += warning
                return "success", note
            self.profile = snapshot.merge(self.profile)
            if (t.provider == "vmos" and self.action == "run" and count == 1
                    and getattr(self, "trace_selection", False) is True and not getattr(self, "round_offset", 0)):
                with suppress(Exception):
                    self._review_departure(args, completed)
            if self.neutral_returned and self.current is not None and self.current.get("done") == completed:
                decision = source = local_clear = paired = None
                reward_frames = None
                if t.provider == "vmos" and self.action == "run" and count == 1 and not getattr(self, "round_offset", 0):
                    with suppress(Exception):
                        reward_frames = self._reward_frames(args, completed)
                if review_log is not None and type(completed) is int and type(count) is int:
                    with suppress(Exception):
                        decision, source = self._paired_result(review_log, verdict) or (None, None)
                        if decision is None:
                            local_clear, paired = self._neutral_shadows(review_log, verdict)
                if ((decision is not None or type(verdict) is str or local_clear is not None or paired is not None)
                        and self.neutral_returned is True
                        and self.action == "run" and t.provider == "vmos"
                        and completed == count == self.current.get("count") == 1 and not getattr(self, "round_offset", 0)
                        and self.current.get("outcome_unknown") is True and self.current.get("victories", 0) == 0
                        and self.current.get("verified", 0) > 0 and not self.stop.is_set() and not self.finish.is_set()):
                    if decision is not None:
                        self.current["outcome_source"] = source
                    if decision is not None or verdict == "defeat":
                        self.current.pop("outcome_unknown")
                        self.current["victories"] = int(decision == "clear")
                        self.neutral_returned = False
                        self.loss_returned = decision != "clear"
                        self.reason = "戰敗後已回到選單，沒有再進場" if self.loss_returned else "已通關並回到選單"
                    elif verdict == "clear" and self.screen_log.trace_selection is True:
                        self.screen_log.usage.setdefault("1", {})["neutral_clear_shadow"] = 1
                    if local_clear is not None:
                        local_clear["neutral_local_shadow"] = 1
                    if paired is not None:
                        self.screen_log.usage.setdefault("1", {}).update(paired)
                    if reviewed is not None:
                        reviewed.pop("neutral_reject_runner", None)
                if tier_sample is not None and review_log is not None and type(completed) is int and completed == 1:
                    with suppress(Exception):
                        self._tier_precheck(review_log, tier_sample, args.identity)
                    tier_sample = None
                if review_log is not None:
                    with suppress(Exception):
                        if (review_log.late_caption is not None and self._verified_return(review_log)
                                and review_log.review_outcome is True and verified_plays(self.current)):
                            self._late_caption = review_log.late_caption
                if reward_frames is not None and not self.stop.is_set() and not self.finish.is_set():
                    with suppress(Exception):
                        seq, before, current = reward_frames
                        self._reward = args.quest, _reward_pair(before, current), seq
                return ("success" if completed == count else "incomplete"), self.reason
            if t.pool and self.action == "run":
                if self.stop.is_set() or self.finish.is_set():
                    return "stopped", "已依要求停止"
                if self.loss_returned:
                    return ("success" if completed == count else "incomplete"), self.reason
                if getattr(self, "pool_drain", False) and completed == args.runs:
                    return "success", "已完成本機最後一輪，正在安排續跑。"
                if completed != count and not self.reason:
                    self.pool_conflict = True
            if completed == count:
                return "success", "已完成 " + str(completed) + " 輪"
            if self.stop.is_set() or self.finish.is_set():
                return "stopped", "已依要求停止"
            self._failure("no_recognized_action")
            return "incomplete", self.reason or "已達本次操作或時間上限"


def _trace_plays(job):
    return job.options.get("testRun") is True or job.options.get("tracePlays") is True


def persist_pool(job, runner, kind, detail, device, profile):
    from django.db.models import CharField, F, Func, Q
    from . import dispatch, pool
    final = kind == "end"
    before = job.detail
    data = dict(detail, started=before["started"], count=before["count"],
                requestedAction=before.get("requestedAction", job.action))
    data.pop("workerControl", None)
    data.pop("returnAfter", None)
    data.pop("returnClaim", None)
    data.pop("resultClaimed", None)
    data.pop("returnState", None)
    data.pop("resultFrom", None)
    if "resultFrom" in before:
        data["resultFrom"] = before["resultFrom"]
        if "returnAfter" in before:
            data["returnAfter"] = before["returnAfter"]
        state = getattr(runner, "return_state", None)
        if type(state) is str and state in RETURN_STATES:
            data["returnState"] = state
    data.pop("tierRevisit", None)
    data.pop("tier_revisit", None)
    data.pop("tier_revisit_steps", None)
    data.pop("tier_revisit_stage", None)
    data.pop("operatorReceipt", None)
    data.pop("calendarReceipt", None)
    data.pop("recheckHome", None)
    data.pop("resumeLogin", None)
    data.pop("grantBinding", None)
    data.pop("resultBinding", None)
    for key in ("refillDoneFrom", *SINGLE_RUN_MODES, *LATE_CAPTION_KEYS, *DEPARTURE_KEYS, *REWARD_FIELDS):
        data.pop(key, None)
    if "videoStats" in data:
        from .vmos_runtime import valid_video_stats
        if not matches_video_request(job, True) or not valid_video_stats(data["videoStats"]):
            data.pop("videoStats")
    if "liveVideoStats" in data:
        from .vmos_runtime import valid_live_video_stats
        if (getattr(runner, "live_video", None) is not True or not _live_runner(job, runner)
                or not valid_live_video_stats(data["liveVideoStats"])):
            data.pop("liveVideoStats")
    for key in ("retryOf", "recheckTransfer", "operatorReceipt", "recheckHome", "resumeLogin",
                "calendarReceipt", "refillDoneFrom", *SINGLE_RUN_MODES):
        if key in before:
            data[key] = before[key]
    for key in ("done", "sent", "verified", "victories"):
        data[key] = before.get(key, 0) + detail.get(key, 0)
    if "usage" in before:
        data["usage"] = deepcopy(before["usage"])
        for number, metrics in detail.get("usage", {}).items():
            row = data["usage"].setdefault(number, {})
            for key, value in metrics.items():
                row[key] = row.get(key, 0) + value
    if "routes" in before:
        data["routes"] = dict(before["routes"])
        for key, value in detail.get("routes", {}).items():
            data["routes"][key] = data["routes"].get(key, 0) + value
    data["events"] = (before.get("events", []) + detail.get("events", []))[-70:]
    if _trace_plays(job) and data["requestedAction"] == "run":
        plays = before.get("plays", []) + detail.get("plays", [])
        data["plays"] = plays[-MAX_PLAYS:]
        if before.get("plays_truncated") or len(plays) > MAX_PLAYS:
            data["plays_truncated"] = True
        if "reuse_trace" in before or "reuse_trace" in detail:
            from .screen_log import MAX_REUSE
            trace = before.get("reuse_trace", []) + detail.get("reuse_trace", [])
            data["reuse_trace"] = trace[-MAX_REUSE:]
            data["reuse_truncated"] = bool(before.get("reuse_truncated") or detail.get("reuse_truncated")
                                           or len(trace) > MAX_REUSE)
    with transaction.atomic():
        if final:
            dispatch.lock()
        tenants = Tenant.objects.select_for_update()
        t = (tenants if final else tenants.only("pk")).get(pk=job.tenant_id)
        rows = Job.objects.select_for_update().filter(pk=job.pk, active=True, execution=job.execution)
        projected = not final and connections[rows.db].vendor == "postgresql"
        if projected:
            rows = rows.only("pk").annotate(
                detail_type=Func(F("detail"), function="jsonb_typeof", output_field=CharField()),
                previous_done=F("detail__done"), had_done=Q(detail__has_key="done"))
        elif not final:
            rows = rows.only("detail")
        current = rows.first()
        if not current:
            return
        if projected:
            if current.detail_type != "object":
                raise RuntimeError("Invalid checkpoint")
            previous = current.previous_done if current.had_done else 0
        else:
            if not final and not isinstance(current.detail, dict):
                raise RuntimeError("Invalid checkpoint")
            previous = current.detail.get("done", 0)
        if (not final and type(previous) is not int) or data["done"] < previous or data["done"] > data["count"]:
            raise RuntimeError("Invalid checkpoint")
        current.detail = data
        if final:
            if (current.options.get("testRun") and getattr(runner, "pool_drain", False)
                    and data["result"] == "success" and data["done"] < data["count"]):
                data.update(result="incomplete", message="原機租期將結束，已停止測試，沒有另租手機。")
            if (data["result"] == "success" and job.action == "run" and data["done"] == data["count"]
                    and not data.get("outcome_unknown") and getattr(runner, "loss_returned", False) is not True):
                data["message"] = f'已完成 {data["done"]} 輪'
            if "resultFrom" in before:
                if data["result"] == "success" and not (
                        current.action == "sync" and not current.stop and not current.command
                        and getattr(runner, "result_from", None) == before["resultFrom"] == current.options.get("resultFrom")
                        and (state == "returned" and current.options.get("resultClaimed") is True
                             or state == "already_menu" and "resultClaimed" not in current.options)):
                    data.update(result="incomplete", message="未能核對結算返回回執。", returnState="unverified")
            else:
                if profile != runner.tenant.profile and (job.action != "link" or data["result"] == "success"):
                    t.profile = profile
                if runner.activities is not None and data["result"] == "success":
                    t.activities = runner.activities
                t.preferences = checked_preferences(runner, t.profile, runner.activities)
            again = pool.finish(current, t, runner, data, device, initial=job)
            if (data.get("outcome_source") in ("paired_caption", "paired_hud")
                    and (again or current.stop or current.command or current.options.get("testRun") is not True
                         or data.get("result") != "success" or data["done"] != 1 or data["count"] != 1)):
                data.pop("outcome_source")
                data.update(victories=before.get("victories", 0), outcome_unknown=True)
                if data.get("result") == "success":
                    data["message"] = "已回到選單，勝負未確認，沒有再進場"
            if again and _trace_plays(job) and data["requestedAction"] == "run":
                current.options["tracePlays"] = True
            current.active = again
            current.result = "pending" if again else data["result"]
            if not again:
                if report := tier_revisit_report(current, runner):
                    data["tierRevisit"] = report
                if report := late_caption_report(current, runner):
                    data.update(report)
                if report := departure_report(current, runner):
                    data.update(report)
                if report := reward_report(current, runner):
                    data.update(report)
                if ("resultFrom" in before and data.get("phase") == "off" and not current.stop and not current.command
                        and current.result in ("success", "incomplete") and current.execution
                        and current.options.get("resultFrom") == getattr(runner, "result_from", None) == before["resultFrom"]
                        and current.options.get("returnAfter") == before.get("returnAfter") == getattr(runner, "return_after", None)
                        and "resultClaimed" not in job.options and "returnState" in data and data["returnState"] == state):
                    claimed = getattr(runner, "result_claimed", None)
                    if claimed is True and current.options.get("resultClaimed") is True:
                        data["returnClaim"] = "claimed"
                    elif (claimed is False and "resultClaimed" not in current.options
                          and state in RETURN_PRE_STATES | RETURN_LOCKED_STATES | {"already_menu"}):
                        data["returnClaim"] = "unclaimed"
                current.options = {}
            current.save()
        else:
            current.save(update_fields=["detail", "updated"])


def persist(job, runner, kind, detail, device, profile):
    if settings.CLOUD and (job.action in ("run", "events") or job.action == "sync" and job.options.get("testRun") is True):
        from .worker_version import worker_version
        version = worker_version()
        detail = dict(detail, worker_version=version if job.detail.get("worker_version", version) == version else "mixed")
    if job.options.get("pool"):
        return persist_pool(job, runner, kind, detail, device, profile)
    restricted = ("resultFrom", "returnAfter", "returnClaim", "returnState", "liveVideo", "liveVideoStats", "tierRevisitCheck", "tierRevisit", "refillDone", "refillDoneFrom",
                  *LATE_CAPTION_KEYS, *DEPARTURE_KEYS, *REWARD_FIELDS)
    if any(k in detail for k in restricted):
        detail = {k: v for k, v in detail.items() if k not in restricted}
    final = kind == "end"
    with transaction.atomic():
        rows = Job.objects.filter(pk=job.pk, tenant_id=job.tenant_id, active=True)
        if settings.CLOUD:
            from . import dispatch
            if final:
                dispatch.lock()
            t = Tenant.objects.select_for_update().only("provider", "handover").get(pk=job.tenant_id)
            if t.removing:
                if final:
                    dispatch.finish_removal(job)
                return
            rows = rows.filter(execution=job.execution)
        changes = dict(detail=detail, updated=timezone.now())
        if final:
            changes.update(active=False, result=detail.get("result", "error"))
            if job.tenant.provider == "vmos":
                changes["options"] = {}
        if not rows.update(**changes):
            return
        if job.action != "preview":
            values = {"phone_state": device}
            if job.action == "link":
                if not final or changes["result"] != "success":
                    Tenant.objects.filter(pk=job.tenant_id).update(**values)
                    return
                fresh = Tenant.objects.select_related("enrollee").get(pk=job.tenant_id)
                new = runner.new_identity
                if (
                    not new
                    or runner.stop.is_set()
                    or not fresh.reserved
                    or fresh.enrollee_id != job.actor_id
                    or not fresh.enrollee
                    or not fresh.enrollee.is_active
                    or not allowed(fresh.enrollee, fresh)
                    or fresh.device != runner.tenant.device
                    or fresh.revision != runner.tenant.revision
                    or fresh.provider == "vmos" and (
                        not can_link(fresh.enrollee, fresh)
                        or not Job.objects.filter(pk=job.pk, stop="").exists()
                        or "grant" in fresh.handover["vmos"] and not fresh.handover["vmos"].get("transfer_sent")
                    )
                ):
                    issue = "授權或裝置已更改，沒有綁定角色。"
                elif fresh.signature and not Identity(fresh.signature).matches(new.label):
                    issue = "新裝置上的角色與原登記畫面不符，沒有完成換機。"
                elif any(
                    Identity(encoded).matches(new.label)
                    for encoded in Tenant.objects.exclude(pk=fresh.pk)
                    .exclude(signature=None)
                    .values_list("signature", flat=True)
                ):
                    issue = "已登記相同的角色畫面，不能重複綁定。"
                else:
                    issue = None
                if issue:
                    Job.objects.filter(pk=job.pk).update(
                        result="incomplete", detail={**detail, "result": "incomplete", "message": issue}
                    )
                    Tenant.objects.filter(pk=job.tenant_id).update(**values)
                    return
                retained = fresh.handover.get("retired", [])
                if fresh.handover.get("previous"):
                    retained.append(fresh.handover["previous"]["device"])
                handover = {"retired": retained} if retained else {}
                if "parked" in fresh.handover:
                    handover["parked"] = fresh.handover["parked"]
                if fresh.provider == "vmos":
                    lease = fresh.handover["vmos"]
                    handover["vmos"] = {key: lease[key] for key in
                                        ("imported", "expires", "order", "assigned", "restored", "batch", "template",
                                         "installed_code", "version_code")
                                        if key in lease}
                values.update(
                    signature=new.raw,
                    enrollee=None,
                    revision=fresh.revision + 1,
                    handover=handover,
                )
                audit(fresh.enrollee, "核對遊戲首頁並綁定角色", fresh)
            if final and runner.activities is not None and changes["result"] == "success":
                values.update(activities=runner.activities, revision=runner.tenant.revision + 1)
            if profile != runner.tenant.profile:
                values.update(profile=profile)
                if final:
                    values["revision"] = runner.tenant.revision + 1
            if final and "revision" in values:
                values["preferences"] = checked_preferences(runner, profile, values.get("activities"))
            Tenant.objects.filter(pk=job.tenant_id).update(**values)
            if settings.CLOUD and final:
                from .game_memory import finish_memory
                finish_memory(runner, changes["result"])


def _video_probe_allowed(job, seconds, worker_until):
    from time import monotonic

    if (type(seconds) is not int or seconds < 0 or not job.execution or not job.active or not matches_video_request(job, True)
            or type(worker_until) not in (float, int) or not monotonic() + seconds < worker_until):
        return False
    return _single_run_allowed(job, seconds, detail__videoProbe=True, detail__count=1, detail__id=job.detail["id"])


def _live_runner(job, runner):
    return (job.active and job.execution and matches_live_request(job, True)
            and getattr(runner, "same_slot", None) == job.options["sameSlot"] == job.options.get("slot")
            and getattr(runner, "job_id", None) == job.pk and getattr(runner, "execution", None) == job.execution)


def _live_video_allowed(job, runner, seconds, *, initial=False):
    from time import monotonic

    try:
        until = getattr(runner, "worker_until", None)
        if (type(seconds) is not int or seconds < 0 or type(until) not in (float, int) or not monotonic() + seconds < until
                or not _live_runner(job, runner)):
            return False
        if initial:
            return _single_run_allowed(job, seconds, detail=job.detail)
        return _single_run_allowed(job, seconds, detail__liveVideo=True, detail__count=1, detail__id=job.detail["id"])
    except Exception:
        return False
    finally:
        close_old_connections()


def _grant_binding(grant, user, nonce, mode, stage, slot, source=None):
    from hmac import digest
    from re import fullmatch

    if (not grant or grant.user_id != user.pk or not grant.tenant_id or not isinstance(nonce, UUID)
            or mode not in (*SINGLE_RUN_MODES, "resultFrom") or not user.has_usable_password()
            or not all(type(v) is str and v for v in (stage, slot, user.password))
            or not all(type(v) is str and fullmatch("[0-9a-f]{64}", v) for v in (grant.auth_hash, grant.digest))):
        return None
    if mode in ("refillDone", "resultFrom"):
        if not source:
            return None
        mode = mode + ":" + source
    payload = json.dumps(["single-run-v1", str(nonce), user.pk, str(grant.tenant_id), mode, stage, slot,
                          grant.digest, user.password], separators=(",", ":")).encode()
    return digest(grant.auth_hash.encode("ascii"), payload, "sha256").hex()


def _single_run_allowed(job, seconds, **checks):
    from django.utils.crypto import constant_time_compare

    rows = (Job.objects.select_related("actor__mcptestgrant", "tenant__poolslot")
            .defer("detail", "tenant__profile", "tenant__activities")
            .filter(pk=job.pk, actor_id=job.actor_id, tenant_id=job.tenant_id, active=True, action="run",
                    execution=job.execution, result="running", stop="", command="", options=job.options, **checks))
    if job.options.get("liveVideo") is True or job.options.get("tierRevisitCheck") is True:
        rows = rows.exclude(detail__has_any_keys=["retryOf", *(k for k in SINGLE_RUN_MODES if k not in job.options)])
    current = rows.first()
    if not current:
        return False
    t, user, opts = current.tenant, current.actor, current.options
    grant = getattr(user, "mcptestgrant", None)
    slot = getattr(t, "poolslot", None)
    modes = [key for key in SINGLE_RUN_MODES if key in opts]
    if len(modes) != 1 or opts[modes[0]] is not True or type(opts.get("grantBinding")) is not str:
        return False
    if modes[0] == "refillDone" and (not grant or grant.job_ids[-2:-1] != [opts.get("refillDoneFrom")]):
        return False
    binding = _grant_binding(grant, user, current.request_key, modes[0], job.detail.get("id"),
                             opts.get("sameSlot"), opts.get("refillDoneFrom"))
    until = timezone.now() + timedelta(seconds=seconds)
    return bool(t.enabled and t.provider == "vmos" and grant and grant.tenant_id == t.pk
                and grant.pool_grant == opts["pool"] == test_pool_grant(t, user)
                and user.is_active and user.is_superuser and user.has_usable_password()
                and binding and constant_time_compare(binding, opts["grantBinding"])
                and (not grant.expires or grant.expires > until) and grant.job_ids and grant.job_ids[-1] == str(job.pk)
                and (grant.all_stages or job.detail["id"] in grant.stage_ids)
                and t.revision == opts.get("revision") and t.device == job.tenant.device and t.signature == job.tenant.signature
                and slot and slot.job_id == job.pk and slot.state == "busy"
                and str(slot.pk) == opts.get("slot") == opts["sameSlot"]
                and _single_run_slot(slot, t) and slot.expires > until)


def _tier_reused_slot(job, runner):
    opts, tenant = job.options, getattr(runner, "tenant", None)
    slot = opts.get("slot")
    if (not tenant or not opts.get("pool") or type(slot) is not str or not slot
            or opts.get("rentVmos") is not False or opts.get("vmosTransfer") is not False or opts.get("upgrade")
            or getattr(runner, "same_slot", None) != opts.get("sameSlot")
            or "sameSlot" in opts and opts["sameSlot"] != slot):
        return False
    lease = tenant.handover.get("vmos") or {}
    return bool(tenant.provider == "vmos" and tenant.pk == job.tenant_id and tenant.device and tenant.signature
                and tenant.pool.get("bound") and tenant.pool.get("grant") == opts["pool"]
                and lease.get("verified") is True and lease.get("assigned") == tenant.device
                and lease.get("order") == "dp" + slot.replace("-", ""))


def _tier_revisit_allowed(job, seconds):
    return (type(seconds) is int and seconds >= 0 and matches_revisit_request(job, True)
            and _single_run_allowed(job, seconds, detail__tierRevisitCheck=True, detail__count=1,
                                    detail__id=job.detail["id"]))


def execute(job, runner, choice):
    close_old_connections()
    runner.round_offset = job.detail.get("done", 0) if job.options.get("pool") else 0
    runner.track_memory = (settings.CLOUD and job.options.get("testRun") is True
                           and (job.action == "events" or job.action == "run" and choice["count"] == 1)
                           and "memory_start" not in job.detail)
    pinned_run = False
    if job.action == "run" and _trace_plays(job):
        runner.play_trace = PlayTrace(runner.round_offset, job.detail.get("sent", 0))
        runner.trace_selection = job.options.get("testRun") is True and choice["count"] == 1
        pinned_run = (settings.CLOUD and runner.trace_selection and not runner.round_offset
                      and job.options.get("slot") == job.options.get("sameSlot")
                      and job.options.get("rentVmos") is False and job.options.get("vmosTransfer") is False)
        runner.tier_preflight = (settings.CLOUD and runner.trace_selection and not runner.round_offset
                                 and _tier_reused_slot(job, runner))
        if pinned_run and matches_video_request(job, True):
            worker_until = getattr(runner, "worker_until", None)
            runner.video_probe = True
            runner.video_probe_allowed = lambda seconds: _video_probe_allowed(job, seconds, worker_until)
    runner.loadout = {k: job.detail[k] for k in ("deckGroup", "spGroup") if k in job.detail}

    def play():
        try:
            runner.work(
                "preview" if job.action == "preview" else "run",
                choice["id"],
                choice["count"] - runner.round_offset,
                choice["sp"],
            )
        except Exception:
            runner.updates.put(("fault", None, None, None))
        finally:
            connections.close_all()

    worker = Thread(target=play, name="Drapo handset")
    try:
        if not valid_run_modes(job):
            raise RuntimeError("Invalid run mode")
        if any(k in job.options for k in ("seekShortage", "liveVideo", "tierRevisitCheck", "refillDone")):
            live = "liveVideo" in job.options
            revisit = "tierRevisitCheck" in job.options
            if not (pinned_run and job.execution and job.active and choice["id"] == job.detail["id"]
                    and (not (revisit or "refillDone" in job.options) or runner.tier_preflight is True and runner.job_id == job.pk
                         and runner.execution == job.execution)
                    and job.detail.get("sent") == job.detail.get("verified") == 0
                    and (_live_video_allowed(job, runner, 0, initial=True) if live else
                         _single_run_allowed(job, 0, detail=job.detail))):
                raise RuntimeError("Invalid single run request")
            if live:
                runner.live_video = True
                runner.live_video_allowed = lambda seconds: _live_video_allowed(job, runner, seconds)
            elif revisit:
                runner.tier_revisit_enabled = True
                runner.tier_revisit_allowed = lambda seconds: _tier_revisit_allowed(job, seconds)
            elif "refillDone" in job.options:
                claimed = dict(job.options, refillClaimed=True)
                if not Job.objects.filter(pk=job.pk, execution=job.execution, active=True, stop="", command="",
                                          result="running", detail=job.detail, options=job.options).update(options=claimed):
                    raise RuntimeError("Refill handoff already claimed")
                job.options = claimed
                runner.refill_done_from = claimed["refillDoneFrom"]
            else:
                runner.seek_shortage = True
        worker.start()
        while True:
            kind, data, device, profile = runner.updates.get()
            if kind == "fault":
                raise RuntimeError("Worker ended")
            persist(job, runner, kind, data, device, profile)
            if kind == "end":
                break
    except Exception:
        runner.stop.set()
        if worker.ident:
            worker.join()
        if job.options.get("pool"):
            from .dispatch import fail_pool
            fail_pool(job.pk, job.execution)
            return
        if settings.CLOUD:
            from .dispatch import fail_nonpool
            fail_nonpool(job.pk, job.execution, "工作中斷，請核對電源及連線狀態。",
                         phone_state={"state": "unknown", "time": stamp()})
            logging.error("Interrupted web task %s", job.pk)
            return
        Job.objects.filter(pk=job.pk, active=True).update(
            active=False,
            result="error",
            detail={**job.detail, "message": "工作中斷，請核對電源及連線狀態。"}, options={},
            updated=timezone.now(),
        )
        if job.action in ("sync", "run", "link", "events"):
            Tenant.objects.filter(pk=job.tenant_id).update(
                phone_state={"state": "unknown", "time": stamp()}
            )
        logging.error("Interrupted web task %s", job.pk)
    finally:
        if worker.ident:
            worker.join()
        with gate:
            registry.pop(job.pk, None)
        connections.close_all()


def request_stop(job_id, how):
    if settings.CLOUD:
        from .dispatch import stop
        return stop(job_id, how)
    with gate:
        entry = registry.get(job_id)
        if not entry:
            return False
        runner, thread = entry
        if how == "stop":
            runner.stop.set()
        elif how == "finish" and not runner.stop.is_set() and runner.action == "run":
            runner.finish.set()
        else:
            return False
        Job.objects.filter(pk=job_id, active=True).update(stop=how)
        return True


@api("POST")
def launch(request, tid):
    return job_info(_launch(request, tid), request.user.is_superuser)


def test_pool_grant(t, user):
    from .pool import operator

    p = t.pool
    if (p.get("bound") and p.get("automatic") and p.get("saved") and not p.get("paused")
            and not t.removing and t.signature and operator(t, user)):
        return p.get("grant")
    return None


def test_slots(t):
    from .models import PoolSlot
    from .pool import DRAIN

    return PoolSlot.objects.filter(tenant=t, device=t.device, state="idle", job=None,
                                   expires__gt=timezone.now() + timedelta(seconds=DRAIN))


def _single_run_slot(slot, t):
    from re import fullmatch
    from .pool import _closed_assignment
    from .vmos_runtime import SKU

    return slot.sku == SKU and fullmatch(r"vmos-[0-9a-f]{64}", slot.device or "") and _closed_assignment(slot, t)


def _matches_single_request(job, enabled, key):
    if type(enabled) is not bool or type(job.detail) is not dict or type(job.options) is not dict:
        return False
    if not enabled:
        return all(data.get(key, False) is False for data in (job.detail, job.options))
    if (job.action != "run" or job.detail.get(key) is not True or "retryOf" in job.detail
            or any(k in job.detail or k in job.options for k in SINGLE_RUN_MODES if k != key)
            or type(job.detail.get("count")) is not int or job.detail["count"] != 1):
        return False
    if not job.active and not job.options:
        return True
    return bool(job.options.get(key) is True and job.options.get("testRun") is True
                and job.options.get("sameSlot") and job.options.get("pool"))


def matches_video_request(job, video_probe):
    return _matches_single_request(job, video_probe, "videoProbe")


def matches_shortage_request(job, seek_shortage):
    return _matches_single_request(job, seek_shortage, "seekShortage")


def matches_live_request(job, live_video):
    return _matches_single_request(job, live_video, "liveVideo")


def matches_revisit_request(job, tier_revisit):
    return _matches_single_request(job, tier_revisit, "tierRevisitCheck")


def matches_refill_request(job, source):
    if not _matches_single_request(job, source is not None, "refillDone"):
        return False
    if source is None:
        return all("refillDoneFrom" not in row for row in (job.detail, job.options))
    return (isinstance(source, UUID) and job.detail.get("refillDoneFrom") == str(source)
            and (not job.options or job.options.get("refillDoneFrom") == str(source)))


REFILL_STOPS = {
    "未能核實回體完成提示的單局來源。": "source",
    "未能確認原角色的首次回體完成提示。": "identity",
    "未能核實唯一的回體完成提示。": "panel",
    **{message: code for code, message in REFILL_PANEL_ERRORS.items()},
    "關卡或回體提示已改變。": "changed",
    "未能核實首次回體提示，沒有重試。": "first_review",
    "回體提示核對期間畫面中斷，沒有重試。": "interrupted",
    "回體提示核對期間出現其他操作或戰鬥。": "activity",
    **{message: code for code, message in REFILL_DISMISSALS.items()},
    "回體提示已改變，沒有操作。": "pre_input",
    "未確認完成提示已關閉，沒有重按。": "not_closed",
}


def matches_refill_parent(job, parent):
    return (matches_refill_request(job, parent.pk) and job.request_key == uuid5(parent.request_key, "stp")
            and parent.updated < job.created)


def _refill_unplayed(job, stage):
    data = job.detail
    if (job.action != "run" or job.active or job.stop or job.command or not job.execution
            or job.result != "incomplete" or type(data) is not dict):
        return False
    usage = data.get("usage")
    return (data.get("phase") == "off" and data.get("id") == stage and data.get("workerControl") == "vmos_session_v1"
            and type(data.get("count")) is int and data["count"] == 1
            and all(type(data.get(k)) is int and data[k] == 0 for k in ("done", "sent", "verified", "victories"))
            and not any(k in data for k in ("retryOf", "operatorReceipt", "outcome_source"))
            and not data.get("plays") and not data.get("outcome_unknown")
            and type(usage) is dict and usage
            and all(type(row) is dict and type(row.get("battle_ms", 0)) is int and not row.get("battle_ms")
                    and not row.get("outcome") for row in usage.values()))


def _refill_rejected(data, incident):
    from drapo.vision_agent import MODEL

    phase, attempts, decisions = incident
    if (phase != "event_run" or attempts != 1 or type(decisions) is not list or len(decisions) != 1
            or type(decisions[0]) is not dict or data["usage"].keys() != {"0", "1"}):
        return False
    proposal = decisions[0]
    frames = proposal.get("frame_ids")
    cost, elapsed, tokens = (proposal.get(k) for k in ("cost", "elapsed_ms", "input_tokens"))
    if (proposal.get("model") != MODEL or proposal.get("called") is not True or proposal.get("reason") != ""
            or proposal.get("action") != "tap" or proposal.get("outcome") != "proposed"
            or proposal.get("target_box_supplied") is not True
            or type(frames) is not list or len(frames) != 1 or type(frames[0]) is not int or not 0 < frames[0] < 2**53
            or proposal.get("frame_ages_ms") != [0] or type(proposal["frame_ages_ms"][0]) is not int
            or type(cost) not in (int, float) or not 0 <= cost < 2**31 / 1_000_000
            or type(elapsed) is not int or not 0 < elapsed <= 600_000 or type(tokens) is not int or not 0 < tokens < 2**31):
        return False
    price = round(cost * 1_000_000)
    expected = dict(calls=1, navigation=1, images_sent=1, images_repeated=0, unpriced=0, input_tokens=tokens,
                    elapsed_ms=elapsed, micro_usd=price, navigation_micro_usd=price)
    passive = ("nav_window_rejected", "nav_menu_wait_window", "nav_menu_wait_motion", "nav_menu_wait_identity",
               "nav_menu_wait_header", "nav_menu_motion_confirmed")
    for row, required in ((data["routes"], {"vision": 1}), (data["usage"]["0"], {}), (data["usage"]["1"], expected)):
        if not required.keys() <= row.keys():
            return False
        for key, value in row.items():
            if type(value) is not int or value < 0:
                return False
            if key in passive or row is data["routes"] and key in ("local", "recovery"):
                continue
            if value != required.get(key, 0):
                return False
    return True


def _refill_unsent(job):
    data = job.detail
    message, routes = data.get("message"), data.get("routes")
    reason = REFILL_STOPS.get(message) if type(message) is str else None
    if (reason not in REFILL_PRECHECKS and reason not in REFILL_DISMISSALS
            or type(data.get("worker_version")) is not str or not re.fullmatch("[0-9a-f]{64}", data["worker_version"])
            or type(routes) is not dict or data.get("plays_truncated") or data.get("reuse_trace") or data.get("reuse_truncated")
            or not data["usage"].keys() <= {"0", "1"}):
        return False
    rows = list(job.screen_incidents.order_by("pk").values_list("phase", "attempts", "decisions")[:3])
    if not rows or rows[-1][:2] != ("menu", 0):
        return False
    decisions = rows[-1][2]
    if (type(decisions) is not list or len(decisions) != 1 or type(decisions[0]) is not dict
            or decisions[0].get("called") is not False or [decisions[0].get(k) for k in ("model", "action", "outcome", "reason")]
            != ["local", "stop", "failed", "menu_unverified"]):
        return False
    if reason in REFILL_DISMISSALS:
        return len(rows) == 2 and _refill_rejected(data, rows[0])
    activity = ("agentInputs", "codex", "vision", "jev", "calls", "jev_calls", "jev_nano_usd",
                "jev_unpriced", "navigation", "wait", "input_tokens", "images_sent", "micro_usd", "unpriced",
                "navigation_micro_usd", "outcome_micro_usd", "wait_micro_usd", "images_repeated",
                "replayed", "replay_success", "nav_replays", "result_replays", "neutral_next_sent", "tier_sent",
                "deal_sent", "deal_verified", "first_sent")
    if any(type(row.get(k, 0)) is not int or row.get(k, 0) for row in (routes, *data["usage"].values()) for k in activity):
        return False
    return len(rows) == 1


def _refill_source(t, grant, source, key, stage, slot):
    child = None
    history = t.jobs.select_for_update().order_by("-created", "-pk")
    for expected, job in zip(reversed(grant.job_ids), history.iterator(chunk_size=8)):
        if (expected != str(job.pk) or job.actor_id != grant.user_id or not _refill_unplayed(job, stage)):
            return False
        if child is None:
            if job.pk != source or not job.created <= slot.updated <= job.updated or uuid5(job.request_key, "stp") != key:
                return False
        elif not matches_refill_parent(child, job):
            return False
        if "refillDone" not in job.detail:
            return (not any(k in job.detail for k in (*SINGLE_RUN_MODES, "refillDoneFrom"))
                    and job.screen_incidents.filter(phase="menu").exists()
                    and not job.screen_incidents.filter(phase__in=("battle", "results")).exists())
        if not _refill_unsent(job):
            return False
        child = job
    return False


def valid_run_modes(job):
    try:
        source = UUID(job.options["refillDoneFrom"]) if "refillDoneFrom" in job.options else None
    except (ValueError, TypeError, AttributeError):
        return False
    if not matches_refill_request(job, source) or "refillClaimed" in job.options:
        return False
    modes = [key for key in SINGLE_RUN_MODES if key in job.options or key in job.detail]
    if not modes:
        return "grantBinding" not in job.options
    return (len(modes) == 1 and _matches_single_request(job, True, modes[0])
            and type(job.options.get("grantBinding")) is str)


def start_test_run(user, tid, stage_id, count, nonce, grant, *, previous=None, video_probe=False, seek_shortage=False,
                   live_video=False, tier_revisit=False, refill_done_from=None):
    if (not settings.CLOUD or grant.user_id != user.pk or grant.tenant_id != tid
            or (stage_id not in grant.stage_ids and not getattr(grant, "all_stages", False))
            or type(count) is not int or not 1 <= count <= grant.rounds):
        raise Problem("不在測試授權範圍內。", 403)
    data = dict(action="run", id=stage_id, count=count, nonce=nonce, confirmed=True)
    return _launch(SimpleNamespace(user=user, data=data), tid, grant=grant, retry_run=previous,
                   video_probe=video_probe, seek_shortage=seek_shortage, live_video=live_video, tier_revisit=tier_revisit,
                   refill_done_from=refill_done_from)


def valid_panel_proof(proof):
    from re import fullmatch

    return type(proof) is str and fullmatch("[0-9a-f]{64}", proof) is not None


def valid_operator_receipt(receipt):
    return (type(receipt) is dict and type(receipt.get("job")) is str and bool(receipt["job"])
            and type(receipt.get("at")) is int and (receipt.keys() == {"job", "at"}
            or receipt.keys() == {"job", "at", "proof"} and valid_panel_proof(receipt["proof"])))


def valid_calendar_receipt(receipt):
    return (type(receipt) is dict and receipt.keys() == {"at", "proof"}
            and type(receipt["at"]) is int and 1 <= receipt["at"] < 2**63 and valid_panel_proof(receipt["proof"]))


_HEADING_BODY = ("heading_body_exact", "heading_body_position", "heading_body_confident")
_BUTTON_READS = ("band_single", "band_ok", "band_inside", "band_covers", "band_center",
                 "button_single", "button_ok", "button_inside", "button_covers", "button_center")


def _matched_panel(row):
    if (row.get("panel_match") is not True or row.get("reference_match", True) is not True
            or row.get("crop_danger", False) is not False or row.get("frame_center_conflict", False) is not False):
        return False
    risks = ("tail_control", "tail_submit", "tail_symbol")
    if row.get("tail_digit", False) is False:
        return all(row.get(k, False) is False for k in risks)
    required = ("tail_single", "tail_below", "tail_clear", "heading_extra_inside", *_HEADING_BODY, *_BUTTON_READS)
    return (row["tail_digit"] is True and all(row.get(k) is False for k in risks)
            and all(row.get(k) is True for k in required))


def _background_recheck(rows):
    flags = {"background_risk", "background_join", "background_border"}
    if not all(row.get("reference_match") is True for row in rows):
        return False
    if not any(row.keys() & flags for row in rows):
        return True
    first, last = rows[0], rows[-1]
    return (len(rows) == 2 and not first.keys() & flags
            and all(row.get(k) is True for row in rows for k in _HEADING_BODY)
            and all(first.get(k) is True and k not in last for k in _BUTTON_READS)
            and last.get("heading_extra_inside") is False and "background_join" not in last
            and last.get("background_border") is True and last.get("background_risk") is False)


def _operator_route(last, previous, receipt, now):
    if not valid_operator_receipt(receipt):
        return None
    if (not last or last.action != "sync" or last.active or last.result != "incomplete" or type(last.detail) is not dict
            or str(last.pk) != receipt["job"] or last.detail.get("recheckTransfer") != str(previous)
            or not last.updated.timestamp() <= receipt["at"] <= now <= receipt["at"] + 90):
        return None
    rows = last.detail.get("transfer_checks")
    required = "panel red rim wings glyphs glyph_pair frame_single frame_button frame_covers".split()
    veto = "control digit crossing external frame_control frame_danger frame_numeric_or_jp frame_other_text".split()
    if (type(rows) is not list or not 1 <= len(rows) <= 2
            or not all(type(row) is dict and "pair" not in row and "fresh" not in row
                       and all(row.get(k) is True for k in required)
                       and all(row.get(k) is False for k in veto) for row in rows)):
        return None
    probe = last.detail.get("transfer_probe")
    prior = last.detail.get("operatorReceipt")
    if any("panel_match" in row for row in rows) or type(prior) is dict and "proof" in prior:
        unreadable = ("panel_text", "button_text", "no_completion", "band_conflict", "button_read",
                      "ocr_timeout", "ocr_error")
        if probe == "background_conflict":
            if not _background_recheck(rows):
                return None
        elif probe not in unreadable:
            return None
        if ("proof" in receipt
                and valid_operator_receipt(prior) and "proof" in prior and prior["proof"] != receipt["proof"]
                and all(_matched_panel(row) for row in rows)):
            return "panel_crossing"
        return None
    if "proof" in receipt and probe != "panel_text":
        return None
    if probe == "panel_crossing":
        return probe
    if probe not in ("button_text", "no_completion", "panel_text"):
        return None
    affix = dict(frame_single_word=True, frame_affix_p=True, frame_affix_s=False, frame_affix_other=False)
    if probe != "button_text":
        affix.update(text=True, frame_conflict=False)
    if probe == "panel_text":
        affix.update(heading_body_exact=True, heading_body_position=True, heading_body_confident=True,
                     heading_extra_inside=True)
        if "proof" in receipt:
            affix.update(tail_single=True, tail_below=True)
    if probe != "button_text" or any(row.get("frame_other_symbol") is True or row.keys() & affix.keys() for row in rows):
        frame = rows[0]
        ordered = ("frame_extra", "frame_ordered_ok", "frame_pair", "frame_rim", "frame_other_symbol")
        legacy = probe == "button_text" and not frame.keys() & affix.keys()
        if (len(rows) == 1 and "operatorReceipt" in last.detail and frame.get("frame_other_letter") is False
                and all(frame.get(k) is True for k in ordered)
                and (legacy or all(frame.get(k) is v for k, v in affix.items()))):
            return "panel_crossing"
        return None
    if (rows[-1].get("frame_rim") is True and rows[-1].get("frame_print") is True
            and all(row.get(k) is True for row in rows for k in _BUTTON_READS)):
        return probe
    return None


def operator_receipt_probe(t, previous, receipt, current=None):
    start = t.jobs.filter(pk=previous).values("created")[:1]
    history = t.jobs.select_for_update().filter(created__gt=start).exclude(pk=current.pk if current else None)
    now = (current.created if current else timezone.now()).timestamp()
    route = reference = None
    backgrounds = set()
    needs_reference = False
    for last in history.order_by("-created"):
        found = _operator_route(last, previous, receipt, now)
        if not found or last.actor_id != t.pool["owner"] or route and found != route:
            return None
        probe = last.detail["transfer_probe"]
        if probe == "panel_crossing" or "operatorReceipt" not in last.detail:
            return None if needs_reference else (found, reference)
        route, receipt, now = found, last.detail["operatorReceipt"], last.created.timestamp()
        if probe == "background_conflict":
            border = "background_border" in last.detail["transfer_checks"][-1]
            if border in backgrounds:
                return None
            backgrounds.add(border)
            needs_reference = True
        elif all(row.get("panel_match") is True and row.get("heading_extra_inside") is False
                 and all(row.get(k) is True for k in _HEADING_BODY) for row in last.detail["transfer_checks"]):
            needs_reference = False
            if reference is None:
                reference = str(last.request_key), receipt["proof"]
    return None


def matches_result_request(job, result_from, return_after=None):
    if type(job.detail) is not dict or type(job.options) is not dict:
        return False
    if result_from is None:
        return return_after is None and not any(k in row for row in (job.detail, job.options)
                for k in ("resultFrom", "resultClaimed", "returnAfter", "returnClaim"))
    if return_after is not None and (not isinstance(return_after, UUID) or return_after == result_from):
        return False
    for row in (job.detail, job.options) if job.active or job.options else (job.detail,):
        if ("returnAfter" in row) != (return_after is not None) or return_after and row["returnAfter"] != str(return_after):
            return False
    if (not isinstance(result_from, UUID) or job.action != "sync" or job.detail.get("resultFrom") != str(result_from)
            or job.request_key != uuid5(return_after or result_from, "return-results")
            or any(k in row for row in (job.detail, job.options) for k in (
                *SINGLE_RUN_MODES, "retryOf", "recheckTransfer", "recheckScan", "recheckHome", "operatorReceipt",
                "calendarReceipt", "resumeLogin", "refillDoneFrom"))):
        return False
    opts = job.options
    return bool(not job.active and not opts or opts.get("testRun") is True and opts.get("pool") and opts.get("sameSlot")
                and opts.get("resultFrom") == str(result_from)
                and all(opts.get(k) is False for k in ("vmosDownload", "vmosTransfer", "rentVmos"))
                and not any(opts.get(k) for k in ("upgrade", "resources", "restart", "afterLink")))


def valid_result_source(source, grant):
    from drapo.vision_agent import MODEL

    if (not source or not grant or source.actor_id != grant.user_id or source.tenant_id != grant.tenant_id
            or str(source.pk) not in grant.job_ids or source.action != "run" or source.active or not source.execution
            or source.stop or source.command or source.result != "incomplete" or type(source.detail) is not dict):
        return False
    data = source.detail
    routes, usage = data.get("routes"), data.get("usage")
    if (data.get("phase") != "off" or data.get("workerControl") != "vmos_session_v1"
            or type(data.get("worker_version")) is not str or not re.fullmatch("[0-9a-f]{64}", data["worker_version"])
            or not data.get("id") or not (grant.all_stages or data["id"] in grant.stage_ids)
            or not verified_plays(data) or data.get("outcome_unknown") or data.get("evidence_incomplete")
            or any(k in data for k in ("operatorReceipt", "outcome_source", "resultFrom"))
            or any(type(data.get(k)) is not int or data[k] != n for k, n in (("count", 1), ("done", 0), ("victories", 0)))
            or type(routes) is not dict or any(routes.get(k) for k in ("agentInputs", "codex"))
            or type(usage) is not dict or type(usage.get("1")) is not dict
            or type(usage["1"].get("battle_ms")) is not int or usage["1"]["battle_ms"] <= 0):
        return False
    rows = list(source.screen_incidents.exclude(phase="caption").order_by("-pk")
                .values_list("phase", "attempts", "decisions")[:2])
    if len(rows) != 2 or rows[0][:2] != ("battle", 0) or rows[1][0] != "results":
        return False
    last, reviews = rows[0][2], rows[1][2]
    return (type(last) is list and len(last) == 1 and type(last[0]) is dict and last[0].get("called") is False
            and [last[0].get(k) for k in ("model", "action", "outcome", "reason")] == ["local", "stop", "failed", "menu_unverified"]
            and type(reviews) is list and len(reviews) == rows[1][1] == usage["1"].get("outcome") > 0
            and all(type(row) is dict and row.get("called") is True
                    and [row.get(k) for k in ("model", "action", "outcome", "reason")] == [MODEL, "stop", "stopped", "no_action"]
                    for row in reviews)
            and source.screen_incidents.filter(phase__in=("results", "loss_return")).count() == 1)


def _unclaimed_return(job):
    data = job.detail
    version, state = data.get("worker_version"), data.get("returnState")
    routes, usage = data.get("routes"), data.get("usage")
    if (job.active or job.options or not job.execution or job.stop or job.command
            or job.result != "incomplete" or data.get("result") != "incomplete" or data.get("phase") != "off"
            or data.get("requestedAction") != "sync" or data.get("message") != RETURN_FAILURE
            or type(version) is not str or not re.fullmatch("[0-9a-f]{64}", version)
            or any(type(data.get(k)) is not int or data[k] != n for k, n in (
                ("count", 1), ("sent", 0), ("verified", 0), ("done", 0), ("victories", 0)))
            or any(data.get(k) for k in ("plays", "plays_truncated", "reuse_trace", "reuse_truncated",
                                         "evidence_incomplete", "outcome_unknown", "moreIncidents"))
            or type(routes) is not dict or not {"local", "recovery"} <= routes.keys()
            or type(usage) is not dict or usage.keys() != {"0"} or type(usage["0"]) is not dict
            or any(routes.get(key) for key in ("agentInputs", "codex"))):
        return False
    if version != LEGACY_RETURN_VERSION:
        return (data.get("returnClaim") == "unclaimed" and type(state) is str
                and state in RETURN_PRE_STATES | RETURN_LOCKED_STATES)
    from .screen_log import JEV_KEYS, NAV_MISS_KEYS, REPLAY_KEYS, SCAN_KEYS

    snapshot = {*JEV_KEYS, *SCAN_KEYS, *REPLAY_KEYS, *NAV_MISS_KEYS, "memory", "replayed", "replay_success",
                "local_waits", "wait_success", "nav_replays"}
    if (state != "unsafe" or "returnAfter" in data or "returnClaim" in data
            or not snapshot <= usage["0"].keys()
            or any(type(n) is not int or n for row in (routes, usage["0"]) for n in row.values())):
        return False
    rows = list(job.screen_incidents.values_list("phase", "attempts", "decisions")[:2])
    if len(rows) != 1 or rows[0][:2] != ("unknown", 0):
        return False
    decisions = rows[0][2]
    return (type(decisions) is list and len(decisions) == 1 and type(decisions[0]) is dict
            and decisions[0].get("called") is False and [decisions[0].get(k) for k in (
                "model", "action", "outcome", "reason")] == ["local", "stop", "failed", "menu_unverified"])


def return_receipt(job):
    data = job.detail
    try:
        source = UUID(data["resultFrom"])
        after = UUID(data["returnAfter"]) if "returnAfter" in data else None
    except (KeyError, TypeError, ValueError, AttributeError):
        return {}
    if (not matches_result_request(job, source, after) or "resultClaimed" in data
            or "resultBinding" in data or job.active and "returnClaim" in data):
        return {}
    receipt = {"resultFrom": str(source)}
    if after:
        receipt["returnAfter"] = str(after)
    if not job.active and not job.options:
        if data.get("returnClaim") == "claimed":
            receipt["returnClaim"] = "claimed"
        elif (job.result == data.get("result") == "success" and data.get("phase") == "off"
              and job.execution and not job.command and not job.stop and data.get("returnState") == "already_menu"
              and data.get("returnClaim") == "unclaimed") or _unclaimed_return(job):
            receipt["returnClaim"] = "unclaimed"
    return receipt


def _result_chain(tenant, grant, source, after, current=None, *, latest):
    ids = grant.job_ids
    if type(ids) is not list or ids.count(str(source)) != 1:
        return
    tail = ids[ids.index(str(source)):]
    query = tenant.jobs.order_by("-created")
    if not latest:
        if not current or str(current.pk) not in tail:
            return
        tail = tail[:tail.index(str(current.pk)) + 1]
        query = query.filter(created__lte=current.created)
    if (len(tail) < 1 + bool(after) + bool(current) or tail[-1] != str(current.pk if current else after or source)
            or any(type(key) is not str for key in tail) or len(set(tail)) != len(tail)):
        return
    chain = list(query[:len(tail)])[::-1]
    if [str(row.pk) for row in chain] != tail or not valid_result_source(chain[0], grant):
        return
    if current:
        chain[-1] = current
    previous = chain[0]
    for row in chain[1:]:
        expected = None if previous.pk == source else previous.pk
        if (row.actor_id != grant.user_id or row.tenant_id != grant.tenant_id or not previous.created <= previous.updated <= row.created
                or not matches_result_request(row, source, expected)):
            return
        if row is current:
            if after != expected:
                return
            break
        if (row.result != "incomplete" or return_receipt(row).get("returnClaim") != "unclaimed"
                or expected and previous.detail["worker_version"] == row.detail["worker_version"]):
            return
        previous = row
    return previous


def result_history(grant, job):
    receipt = return_receipt(job)
    if not receipt:
        return False
    after = UUID(receipt["returnAfter"]) if "returnAfter" in receipt else None
    return bool(_result_chain(grant.tenant, grant, UUID(receipt["resultFrom"]), after, job, latest=False))


def valid_result_chain(tenant, grant, source, after, *, current=None, slot=None):
    from .worker_version import worker_version

    previous = _result_chain(tenant, grant, source, after, current, latest=True)
    return bool(previous and (not slot or previous.created <= slot.updated <= previous.updated)
                and (not after or previous.detail["worker_version"] != worker_version()))


def start_test_operation(grant, action, nonce, previous=None, *, checked_job=None, observed_at=None, proof=None,
                         home_only=False, resume_login=False, calendar_proof=None, result_from: UUID | None = None,
                         return_after: UUID | None = None):
    if result_from is not None and any(v is not None for v in (previous, checked_job, observed_at, proof, calendar_proof)):
        raise Problem("結算返回不能混用其他核對資料。", 400)
    if not settings.CLOUD or action not in ("sync", "events") or action not in grant.actions:
        raise Problem("不在測試授權範圍內。", 403)
    receipt = calendar = None
    if calendar_proof is not None:
        if checked_job is not None or proof is not None:
            raise Problem("登入提示與引繼核對資料不可混用。", 400)
        calendar = {"proof": calendar_proof, "at": observed_at}
    elif checked_job is not None or observed_at is not None or proof is not None:
        if (home_only or action != "sync" or not previous or not isinstance(checked_job, UUID)
                or type(observed_at) is not int or proof is not None and not valid_panel_proof(proof)):
            raise Problem("引繼核對資料不完整。", 400)
        receipt = {"job": str(checked_job), "at": observed_at}
        if proof is not None:
            receipt["proof"] = proof
    data = dict(action=action, nonce=nonce, confirmed=True)
    return _launch(SimpleNamespace(user=grant.user, data=data), grant.tenant_id, grant=grant, recheck=previous,
                   operator_receipt=receipt, home_only=home_only, resume_login=resume_login, calendar_receipt=calendar,
                   result_from=result_from, return_after=return_after)


def matches_home_request(job, home_only, origin, resume_login=False):
    if (type(home_only) is not bool or type(resume_login) is not bool
            or type(job.detail) is not dict or type(job.options) is not dict):
        return False
    if not resume_login and any(k in job.detail or k in job.options for k in ("resumeLogin", "calendarReceipt")):
        return False
    if not home_only:
        return not resume_login and "recheckHome" not in job.detail and "recheckHome" not in job.options
    if job.action != "sync" or not origin:
        return False
    fields = [job.detail]
    if job.active or job.options:
        if any(job.options.get(k) is not False for k in ("vmosDownload", "vmosTransfer", "rentVmos")):
            return False
        fields.append(job.options)
    if any("calendarReceipt" in data for data in fields):
        if not all(valid_calendar_receipt(data.get("calendarReceipt"))
                   and data["calendarReceipt"] == job.detail.get("calendarReceipt") for data in fields):
            return False
    return all(data.get("recheckHome") is True and data.get("recheckTransfer") == origin
               and (not resume_login or data.get("resumeLogin") is True)
               and "operatorReceipt" not in data for data in fields)


def _launch(request, tid, *, grant=None, recheck=None, retry_run=None, operator_receipt=None, home_only=False,
            resume_login=False, calendar_receipt=None, video_probe=False, seek_shortage=False, live_video=False,
            tier_revisit=False, refill_done_from=None, result_from: UUID | None = None, return_after: UUID | None = None):
    data = request.data
    action = data.get("action")
    transfer = str(recheck) if action == "sync" and recheck is not None else None
    if refill_done_from is not None and not isinstance(refill_done_from, UUID):
        raise Problem("原工作編號無效。", 400)
    flags = video_probe, seek_shortage, live_video, tier_revisit, refill_done_from is not None
    if any(type(flag) is not bool for flag in flags) or sum(flags) > 1:
        raise Problem("只可指定一種單局測試模式。", 403)
    pinned_run = any(flags)
    if return_after is not None and (not isinstance(return_after, UUID) or not result_from or return_after == result_from):
        raise Problem("未能核對結算返回來源。", 403)
    if result_from is not None and (
            not settings.CLOUD or not grant or not grant.pool_grant or not request.user.is_superuser
            or grant.user_id != request.user.pk or grant.tenant_id != tid or action != "sync" or action not in grant.actions
            or not isinstance(result_from, UUID) or data.get("nonce") != uuid5(return_after or result_from, "return-results")
            or set(data) != {"action", "confirmed", "nonce"} or data.get("confirmed") is not True
            or pinned_run or retry_run is not None or recheck is not None or operator_receipt is not None
            or home_only or resume_login or calendar_receipt is not None):
        raise Problem("未授權單獨返回結算選單。", 403)
    if pinned_run and (
            not settings.CLOUD or not grant or not grant.pool_grant or not request.user.is_superuser
            or grant.user_id != request.user.pk
            or grant.tenant_id != tid or action != "run" or type(data.get("count")) is not int or data["count"] != 1
            or retry_run is not None or recheck is not None or operator_receipt is not None or "recover" in data):
        raise Problem("只可為已授權的原機單局測試指定一種模式。", 403)
    if type(resume_login) is not bool or resume_login and home_only is not True:
        raise Problem("只可在已核對的原機接續登入。", 403)
    if calendar_receipt is not None and (not resume_login or not valid_calendar_receipt(calendar_receipt)):
        raise Problem("登入獎勵核對資料不完整。", 400)
    if type(home_only) is not bool or home_only and (
            not settings.CLOUD or not grant or not grant.pool_grant or grant.user_id != request.user.pk
            or grant.tenant_id != tid or action != "sync" or action not in grant.actions
            or not isinstance(recheck, UUID) or transfer not in grant.job_ids
            or operator_receipt is not None or retry_run is not None or "recover" in data):
        raise Problem("未授權核對引繼原機的角色首頁。", 403)
    if action not in ("refresh", "sync", "run", "preview", "link", "events"):
        raise Problem("不支援這個操作。")
    if set(data) - {
        "action",
        "id",
        "count",
        "sp",
        "deckGroup",
        "spGroup",
        "confirmed",
        "revision",
        "nonce",
        "knownResources",
        "restartOnError",
        "codexRecovery",
        "agentActions",
        "agentLimit",
        "createCloud",
        "rentVmos",
        "recover",
        "vmosTransfer",
        "vmosDownload",
    }:
        raise Problem("請使用本頁的加密引繼表單，勿直接提交帳號或密碼。")
    member = settings.CLOUD and not request.user.is_superuser
    if member and {"createCloud", "rentVmos", "vmosTransfer", "vmosDownload"}.intersection(data):
        raise Problem("請透過已分配的角色開始引繼。", 403)
    allow_resource = data.get("knownResources", False)
    allow_restart = data.get("restartOnError", False)
    allow_codex = data.get("codexRecovery", False)
    if settings.CLOUD and (allow_resource or allow_restart or allow_codex):
        raise Problem("雲端工作不支援 Mac 專用的下載、重開或 Codex 選項。")
    control = data.get("agentActions", False)
    limit = data.get("agentLimit", 1)
    if (
        type(control) is not bool
        or type(limit) is not int
        or not 1 <= limit <= 3
        or (control or limit != 1)
        and allow_codex is not True
    ):
        raise Problem("請核對 Agent 權限及每次工作的呼叫上限。")
    if (
        type(allow_codex) is not bool
        or allow_codex
        and (
            not request.user.is_superuser
            or not settings.LOCAL
            or action not in ("sync", "events", "run")
        )
    ):
        raise Problem("只有本機管理員可以在同步、活動掃描或刷關時啟用 Codex。", 403)
    if (
        type(allow_resource) != bool
        or type(allow_restart) != bool
        or (allow_resource or allow_restart)
        and (action != "sync" or not request.user.is_superuser)
    ):
        raise Problem("只有管理員可以在同步時允許資源下載和下載失敗時重開遊戲。", 403)
    try:
        key = UUID(str(data.get("nonce")))
    except ValueError:
        raise Problem("請重新提交。") from None
    if settings.CLOUD:
        from . import dispatch
        dispatch.check_heartbeat()
    with gate:
        if closing:
            raise Problem("伺服器正在關閉。", 503)
        with transaction.atomic():
            if settings.CLOUD:
                dispatch.lock()
            t = tenant_for(request, tid, operate=True)
            if t.removing:
                raise Problem("遊戲帳號正在移除，不能再啟動工作。", 409)
            if settings.CLOUD and t.provider not in ("clousd", "vmos"):
                raise Problem("雲端只支援 Clousd 及 VMOS 手機。")
            if t.provider == "vmos" and not settings.CLOUD:
                raise Problem("VMOS 只可由雲端 Worker 處理。")
            if home_only and (t.provider != "vmos" or grant.pool_grant != t.pool.get("grant")):
                raise Problem("未授權核對引繼原機的角色首頁。", 403)
            if (pinned_run or result_from is not None) and (t.provider != "vmos" or grant.pool_grant != t.pool.get("grant")):
                raise Problem("未授權使用這部原機。", 403)
            previous = Job.objects.filter(tenant=t, request_key=key).first()
            if previous:
                if (previous.actor_id != request.user.pk or not matches_home_request(previous, home_only, transfer, resume_login) or
                        not matches_result_request(previous, result_from, return_after) or
                        not matches_video_request(previous, video_probe) or
                        not matches_shortage_request(previous, seek_shortage) or
                        not matches_live_request(previous, live_video) or
                        not matches_revisit_request(previous, tier_revisit) or
                        not matches_refill_request(previous, refill_done_from) or
                        previous.detail.get("recheckTransfer") != transfer or
                        previous.detail.get("operatorReceipt") != operator_receipt or
                        previous.detail.get("calendarReceipt") != calendar_receipt or
                        previous.detail.get("requestedAction", previous.action) != action):
                    raise Problem("請重新提交本次工作。", 409)
                if grant and (str(previous.pk) not in grant.job_ids or action == "run" and (previous.detail.get("id") != data["id"]
                              or previous.detail.get("count") != data["count"])):
                    raise Problem("此請求編號已用於其他工作。", 409)
                return previous
            if t.provider == "vmos" and action in dispatch.GAME_ACTIONS and MasterImage.blocked():
                raise Problem(dispatch.UPDATE_REQUIRED, 409)
            if Job.objects.filter(tenant=t, active=True).exists():
                raise Problem("這個帳號已有工作正在執行。", 409)
            automatic_pool = grant and grant.pool_grant
            recovery = None
            if result_from is not None:
                source = t.jobs.select_for_update().filter(pk=result_from).first()
                recovery = test_slots(t).select_for_update().first()
                if (test_pool_grant(t, request.user) != grant.pool_grant or not source
                        or not recovery or not _single_run_slot(recovery, t)
                        or not valid_result_chain(t, grant, result_from, return_after, slot=recovery)):
                    raise Problem("未能核對原機最近一局的結算狀態。", 409)
            if transfer is not None:
                from .pool import transfer_retry_slot
                if (not automatic_pool or automatic_pool != t.pool.get("grant") or retry_run or "recover" in data
                        or transfer not in grant.job_ids):
                    raise Problem("未授權核對引繼原機。", 403)
                recovery = transfer_retry_slot(t, request.user, transfer, home_only=home_only)
            if operator_receipt is not None:
                checked = transfer and operator_receipt_probe(t, transfer, operator_receipt)
                if not checked or grant.job_ids[-1] != operator_receipt["job"]:
                    raise Problem("未能核對最近一次原機回執或回執已過期。", 409)
                operator_probe, _ = checked
            if retry_run:
                from .pool import navigation_retry_slot, update
                if not automatic_pool or action != "run" or data["count"] != 1:
                    raise Problem("沒有接續導航的授權。", 403)
                if t.jobs.filter(pk=retry_run, detail__refillDone=True).exists():
                    raise Problem("不可重派回體後接續工作。", 409)
                recovery = navigation_retry_slot(t, grant, retry_run, data["id"])
                t.pool["paused"] = False
                update(t)
                audit(request.user, "恢復自動管理", t, str(retry_run))
            if grant:
                if automatic_pool:
                    if transfer is None and automatic_pool != test_pool_grant(t, request.user):
                        raise Problem("自動派機授權已變更，請重新核對測試帳號。", 403)
                elif t.provider != "vmos" or not t.device or (t.pool and not t.pool.get("bound")):
                    raise Problem("測試只可使用已綁定的 VMOS 原機。", 409)
                prefs = t.preferences
                data.update(revision=t.revision, sp=prefs.get("sp") if prefs.get("sp") in modes(t.profile) else "off",
                            deckGroup=prefs.get("deckGroup"), spGroup=prefs.get("spGroup"))
            if type(data.get("revision")) != int or data["revision"] != t.revision:
                raise Problem("角色或權限剛更新，請重新核對。", 409)
            pooled = bool(t.pool) and action != "preview"
            if recheck and transfer is None:
                from .pool import scan_retry_slot
                if not automatic_pool or action != "events" or not pooled:
                    raise Problem("未授權接續掃描。", 403)
                recovery = scan_retry_slot(t, request.user, recheck)
            if "recover" in data:
                from .pool import retry_slot, update
                if (not pooled or data["recover"] is not True or action not in ("sync", "run")
                        or action == "run" and data.get("count") != 1 or data.get("confirmed") is not True):
                    raise Problem("原機只可接續同步或一輪刷關。", 409)
                recovery = retry_slot(t, request.user, lock=True)
                if not recovery:
                    raise Problem("原機已不可用，沒有另行租機。", 409)
                t.pool["paused"] = False
                update(t)
            initial = False
            if pooled:
                from .pool import operator
                if not operator(t, request.user) or action in ("refresh", "link"):
                    raise Problem("只有持有人可管理自己的遊戲帳號。", 403)
                if t.pool.get("paused") and transfer is None:
                    raise Problem("請先恢復管理。", 403)
                if not t.pool.get("automatic") or not t.pool.get("saved"):
                    raise Problem("請先保存引繼資料。", 409)
                if grant and (not automatic_pool or pinned_run):
                    recovery = test_slots(t).select_for_update().first()
                    if not recovery or pinned_run and not _single_run_slot(recovery, t):
                        raise Problem("原機不可用，沒有另行租機。", 409)
                initial = not t.pool["bound"]
                if initial and (action not in ("sync", "run") or not can_link(request.user, t)):
                    raise Problem("請先同步角色。", 409)
                if {"rentVmos", "vmosTransfer", "vmosDownload"}.intersection(data):
                    raise Problem("無法指定租機或引繼選項。")
            if action == "link":
                if member and t.provider != "vmos":
                    raise Problem("請聯絡管理員為此角色安排引繼。", 403)
                if not t.reserved or not t.label or t.enrollee_id != request.user.pk:
                    raise Problem("只有指定的角色持有人可開啟引繼。", 403)
            elif action == "refresh" and settings.CLOUD and request.user.is_superuser and t.check_old_phone:
                pass
            elif not pooled and action != "preview" and not (t.device and t.signature and t.label and not t.reserved):
                raise Problem("這個租戶未綁定裝置。", 409)
            vm_link = action == "link" and t.provider == "vmos"
            if not pooled and t.provider == "vmos" and action != "preview" and not lease_current(t):
                raise Problem("此角色的使用期限已結束，請聯絡管理員。" if member else
                              "此 VMOS 租期已結束或未能核對，沒有續租或建立其他裝置。", 409)
            if vm_link and t.vmos_setup == "uncertain":
                raise Problem("引繼準備尚未完成，請聯絡管理員。" if member else
                              "還原結果未明，請核對 VMOSCloud 原批次。沒有重送。", 409)
            if vm_link and not can_link(request.user, t):
                raise Problem("這次引繼的授權已失效，請聯絡管理員。", 403)
            sponsored = member and vm_link and not pooled
            rent = vm_link and t.vmos_setup == "new"
            if sponsored:
                lease = t.handover["vmos"]
                automatic, download = not lease.get("transfer_sent"), not lease.get("download_sent")
            else:
                automatic, download = data.get("vmosTransfer", False), data.get("vmosDownload", False)
            if not sponsored and data.get("rentVmos", False) is not rent:
                raise Problem("請明確確認以 US$1 租用 VMOS 香港 V08 一天，不續租。")
            if (type(automatic) is not bool or type(download) is not bool or
                    (automatic or download) and (not vm_link or t.vmos_setup == "existing") or
                    automatic and t.handover.get("vmos", {}).get("transfer_sent") or
                    download and t.handover.get("vmos", {}).get("download_sent")):
                raise Problem("請重新核對 VMOS 引繼及下載授權。")
            creating = action == "link" and t.cloud_setup == "new"
            if data.get("createCloud", False) is not creating:
                raise Problem("請重新核對是否使用共用餘額建立一部新手機。")
            if creating and t.managed_play and play_account.state() != "ready":
                raise Problem("請先由管理員在 Mac 設定並解鎖 Google Play 帳戶，尚未建立手機。", 409)
            if action in ("run", "sync", "link", "events"):
                if data.get("confirmed", member) is not True:
                    raise Problem("請確認本次操作。")
                if (
                    not pooled and Job.objects.filter(active=True, action__in=("run", "sync", "link", "events")).exclude(options__has_key="pool").count()
                    >= 4
                ):
                    raise Problem("已有四部手機運作中，請稍後再試。", 409)
            choice = (
                validate_choice(t, data, live=action == "run")
                if action in ("run", "preview")
                else dict(id="grass", count=1, sp="off")
            )
            if not settings.CLOUD:
                runner = Runner(t, action, allow_resource, allow_restart, allow_codex)
            if action == "link" and not pooled and not creating and not rent:
                t.handover["started"] = True
                t.save(update_fields=["handover"])
            first = dict(**choice, started=stamp(), phase="check", sent=0, verified=0, done=0, events=[])
            mode_options = {}
            if result_from is not None:
                from django.utils.crypto import constant_time_compare

                binding = _grant_binding(grant, request.user, key, "resultFrom", source.detail["id"],
                                         str(recovery.pk), str(source.pk))
                if not binding or not constant_time_compare(grant.auth_hash, request.user.get_session_auth_hash()):
                    raise Problem("測試授權已變更，未啟動手機。", 403)
                first["resultFrom"] = mode_options["resultFrom"] = str(result_from)
                if return_after is not None:
                    first["returnAfter"] = mode_options["returnAfter"] = str(return_after)
                mode_options.update(resultBinding=binding, vmosTransfer=False, vmosDownload=False, rentVmos=False)
            if pinned_run:
                from django.utils.crypto import constant_time_compare

                mode = SINGLE_RUN_MODES[flags.index(True)]
                source = str(refill_done_from) if refill_done_from else None
                if source and not _refill_source(t, grant, refill_done_from, key, choice["id"], recovery):
                    raise Problem("未核對原機回體前的單局工作。", 409)
                binding = _grant_binding(grant, request.user, key, mode, choice["id"], str(recovery.pk), source)
                if not binding or not constant_time_compare(grant.auth_hash, request.user.get_session_auth_hash()):
                    raise Problem("測試授權已變更，未啟動手機。", 403)
                first[mode] = True
                mode_options = {mode: True, "grantBinding": binding}
                if source:
                    first["refillDoneFrom"] = mode_options["refillDoneFrom"] = source
            if retry_run:
                first["retryOf"] = str(retry_run)
            if transfer is not None:
                first["recheckTransfer"] = transfer
                if home_only:
                    first["recheckHome"] = True
                    if resume_login:
                        first["resumeLogin"] = mode_options["resumeLogin"] = True
                        if calendar_receipt is not None:
                            first["calendarReceipt"] = mode_options["calendarReceipt"] = calendar_receipt
                if operator_receipt is not None:
                    first["operatorReceipt"] = operator_receipt
            if pooled:
                first.update(phase="queued", message="已加入工作佇列。", requestedAction=action)
            job = Job.objects.create(
                tenant=t,
                actor=request.user,
                action="link" if initial else action,
                request_key=key,
                result="pending" if settings.CLOUD else "running",
                options=dict(resources=allow_resource, restart=allow_restart, revision=t.revision,
                             **({"pool": t.pool["grant"], "afterLink": initial and action == "run"} if pooled else {}),
                             **({"sameSlot": str(recovery.pk)} if recovery else {}),
                             **({"testRun": True} if grant else {}),
                             **mode_options,
                             **({"recheckHome": True, "vmosDownload": False, "vmosTransfer": False,
                                 "rentVmos": False} if home_only else {}),
                             **({"operatorReceipt": operator_receipt, "operatorProbe": operator_probe}
                                if operator_receipt is not None else {}),
                             **({"recheckTransfer": transfer} if transfer is not None else
                                {"recheckScan": str(recheck)} if recheck else {}),
                             **({"allocation": lease["order"]} if sponsored else {}),
                             **({"rentVmos": rent, "vmosTransfer": automatic, "vmosDownload": download}
                                if vm_link else {})) if settings.CLOUD else {},
                detail=first,
            )
            if calendar_receipt is not None and not 0 <= job.created.timestamp() - calendar_receipt["at"] <= 120:
                raise Problem("登入獎勵觀測時間無效或已過期。", 409)
            if not settings.CLOUD:
                runner.configure_agent(job, choice, control, limit)
                runner.job_id = job.pk
            note = (
                catalogue_for(t)[choice["id"]].title
                if action in ("run", "preview")
                else " · ".join(
                    label
                    for flag, label in (
                        (allow_resource, "允許一次 20 或 21 MB 資源下載"),
                        (allow_restart, "下載失敗可重開遊戲一次"),
                    )
                    if flag
                )
            )
            if creating:
                note = "已確認使用共用餘額建立一部專屬 Clousd 手機"
            if vm_link:
                note = "VMOS · 已確認日租 US$1，不續租" if rent else "VMOS · 沿用原機"
                if sponsored:
                    note = "管理員授權的單次引繼 · " + note
                if automatic:
                    note += " · 允許一次加密引繼"
                if download:
                    note += " · 允許一次已核對的 923 或 928 MB 下載" if pooled else " · 允許一次已核對的 923 MB 下載"
            if allow_codex:
                mode = "可操作" if control else "只判讀"
                note = " · ".join(filter(None, (note, f"Codex {mode}，最多 {limit} 次")))
            audit(
                request.user,
                {
                    "run": "MCP 測試刷關" if grant else "開始刷關",
                    "sync": "MCP 測試結算返回" if result_from is not None else "同步帳號",
                    "refresh": "查詢手機",
                    "preview": "離線試跑",
                    "link": "開啟遊戲引繼",
                    "events": "掃描活動",
                }[action],
                t,
                note,
            )
            if settings.CLOUD and action == "preview":
                from .cloud_vision import preview
                job.result, message = preview(t, catalogue_for(t)[choice["id"]])
                job.active = False
                job.detail.update(phase="preview", message=message)
                job.save(update_fields=["active", "result", "detail", "updated"])
                return job
        if settings.CLOUD:
            if grant:
                transaction.on_commit(dispatch.wake)
            else:
                dispatch.wake()
            return job
        thread = Thread(target=execute, args=(job, runner, choice), name="Drapo job")
        registry[job.pk] = (runner, thread)
        try:
            thread.start()
        except RuntimeError:
            registry.pop(job.pk, None)
            Job.objects.filter(pk=job.pk).update(active=False, result="error")
            raise Problem("未能啟動工作。", 503)
    return job


def handoff_signal(request, tid, *, signal="home"):
    try:
        jid = UUID(str(request.data["job"]))
    except ValueError:
        raise Problem("找不到引繼工作。", 404) from None
    with gate, transaction.atomic():
        t = tenant_for(request, tid, operate=True)
        if not t.reserved or not t.enrollee_id:
            raise Problem("這個租戶沒有待處理的引繼。", 403)
        if settings.CLOUD and not request.user.is_superuser:
            raise Problem("請在本頁完成引繼。", 403)
        if t.managed_play or signal in ("resume", "store"):
            if not request.user.is_superuser:
                raise Problem("只有管理員可以處理雲手機登入及引繼。", 403)
        elif t.enrollee_id != request.user.pk:
            raise Problem("只有指定持有人可以操作這次引繼。", 403)
        job = (
            Job.objects.select_related("actor").select_for_update(of=("self",))
            .filter(pk=jid, tenant=t, action="link", actor_id=t.enrollee_id, active=True, stop="")
            .first()
        )
        if settings.CLOUD and job:
            if (not job.actor.is_active or not allowed(job.actor, t) or job.command
                    or job.detail.get("phase") != "handoff" or t.managed_play
                    or signal not in ("home", "store") or (signal == "store" and
                    (t.cloud_setup != "assigned" or job.detail.get("installNeeded") is not True))):
                raise Problem("引繼尚未就緒或已結束。", 409)
            job.command = signal
            job.save(update_fields=["command"])
            audit(request.user, "確認已到遊戲首頁" if signal == "home" else "要求重開遊戲商店", t)
            return {"reading": True} if signal == "home" else {"queued": True}
        entry = registry.get(jid)
        if (
            not job
            or not job.actor.is_active
            or not allowed(job.actor, t)
            or job.detail.get("phase") != ("play" if signal == "resume" else "handoff")
            or not entry
            or entry[0].stop.is_set()
            or entry[0].ready.is_set()
        ):
            raise Problem("引繼尚未就緒或已結束。", 409)
        runner = entry[0]
        if signal == "resume":
            if (
                not t.managed_play
                or t.cloud_setup != "assigned"
                or runner.play_resume.is_set()
                or job.detail.get("playStep") not in play_store.ATTENTION
            ):
                raise Problem("目前沒有等候核對的 Google Play 操作。", 409)
            audit(request.user, "管理員確認繼續設定 Google Play", t)
            runner.play_resume.set()
            return {"queued": True}
        if signal == "store":
            if (
                t.managed_play
                or t.cloud_setup != "assigned"
                or job.detail.get("installNeeded") is not True
                or runner.store_requested.is_set()
            ):
                raise Problem("目前毋須重開商店，請核對雲手機畫面。", 409)
            audit(request.user, "要求重開日版遊戲的 Google Play 頁面", t)
            runner.store_requested.set()
            return {"queued": True}
        if t.managed_play and job.detail.get("playStep") != "opened":
            raise Problem("尚未確認遊戲已啟動。", 409)
        audit(request.user, "確認已到遊戲首頁", t)
        runner.ready.set()
    return {"reading": True}


@api("POST")
def ready(request, tid):
    if set(request.data) != {"job", "home"} or request.data["home"] is not True:
        raise Problem("請先確認已進入遊戲首頁，切勿在此提交引繼資料。")
    return handoff_signal(request, tid)


@api("POST", admin=True)
def open_store(request, tid):
    if set(request.data) != {"job"}:
        raise Problem("只能重開日版遊戲的商店頁。")
    return handoff_signal(request, tid, signal="store")


@api("POST", admin=True)
def resume_play(request, tid):
    if set(request.data) != {"job"}:
        raise Problem("請直接在 Google 完成驗證，這裡不接收任何登入資料。")
    return handoff_signal(request, tid, signal="resume")


@api("POST")
def cancel(request, tid):
    t = tenant_for(request, tid, operate=True)
    try:
        job_id = UUID(str(request.data.get("job")))
    except ValueError:
        raise Problem("找不到此工作。", 404) from None
    job = Job.objects.filter(pk=job_id, tenant=t, active=True).first()
    how = request.data.get("action")
    if not job:
        raise Problem("找不到此工作。", 404)
    _cancel(request.user, t, job, how)
    return {"stopping": how}


def resolve_interrupted_test_run(grant, job_id, step, *, device_proof=None):
    from . import dispatch, pool
    from .models import Audit, PoolSlot

    denied = Problem("未能核對失聯測試工作或管理授權，沒有更改。", 409)
    if (not settings.CLOUD or step not in ("close", "resume", "reattach") or not grant.pool_grant
            or (step == "reattach") != (device_proof is not None)
            or not grant.job_ids or grant.job_ids[-1] != str(job_id)):
        raise denied
    row = dispatch.lock()
    user = grant.user
    t = tenant_for(SimpleNamespace(user=user), grant.tenant_id, operate=True)
    job = t.jobs.select_for_update().first()
    p = t.pool
    if (not job or job.pk != job_id or job.actor_id != user.pk or job.action != "run"
            or job.stop or job.command or job.execution in ("", "starting") or job.detail.get("count") != 1
            or not job.detail.get("id") or not (grant.all_stages or job.detail["id"] in grant.stage_ids)
            or t.provider != "vmos" or t.removing or not t.signature or not pool.operator(t, user)
            or not (p.get("automatic") and p.get("bound") and p.get("saved")) or grant.pool_grant != p.get("grant")
            or row.inventory_pending or row.vmos_pending or dispatch._master_work().exists() or MasterImage.blocked()
            or pool.pending_removals().exists() or Job.objects.filter(active=True).exclude(pk=job_id).exists()):
        raise denied
    event = "結清失聯測試工作"
    trail = Audit.objects.filter(tenant=t)
    slots = PoolSlot.objects.select_for_update().filter(tenant=t)
    if step == "reattach":
        data = job.detail
        if (row.execution or job.active or job.result != "error" or job.options != {}
                or not user.is_superuser or not user.has_usable_password() or grant.sync_role is not True
                or grant.expires and grant.expires <= timezone.now() or grant.job_ids.count(str(job_id)) != 1
                or not all(p.get(k) is True for k in ("paused", "shared", "automatic", "saved", "bound"))
                or t.device or "vmos" in t.handover or slots.exists() or job.screen_incidents.exists()
                or not matches_shortage_request(job, True) or type(data.get("started")) is not str or not data["started"]
                or any(type(data.get(k)) is not int for k in ("sent", "verified", "done"))
                or data != dict(**validate_choice(t, data, live=False), started=data["started"], phase="paused",
                                requestedAction="run", seekShortage=True, message=pool.LOST,
                                sent=0, verified=0, done=0, events=[])):
            raise denied
        slot = pool.reattach_slot(t, user, job, device_proof)
        if not slot or not _single_run_slot(slot, None):
            raise denied
        t.device, t.label = slot.device, "VMOS · V08 · " + slot.pk.hex[:6]
        t.handover.update(vmos=dict(slot.receipt), started=True)
        slot.tenant, slot.state = t, "idle"
        slot.save(update_fields=["tenant", "state", "updated"])
        p["paused"] = False
        pool.update(t)
        audit(user, "回掛已核對原機", t, str(job_id))
    elif step == "close":
        cutoff = timezone.now() - dispatch.HEARTBEAT_TIMEOUT
        if (not job.active or job.result != "running" or job.options.get("testRun") is not True
                or not t.device or p.get("paused") is not False or job.options.get("pool") != grant.pool_grant
                or job.options.get("revision") != t.revision or row.execution != job.execution
                or row.updated >= cutoff or job.updated >= cutoff
                or trail.filter(at__gte=job.created, event__in=("暫停自動管理", "恢復自動管理")).exists()):
            raise denied
        slot = slots.filter(job=job, state="busy", device=t.device, owner_id=pool.scope(t)).first()
        if not slot or str(slot.pk) != job.options.get("slot"):
            raise denied
        pool.interrupted(job)
        row.execution, row.updated = "", timezone.now()
        row.save(update_fields=["execution", "updated"])
        t.refresh_from_db(fields=["revision"])
        audit(user, event, t, f"{job_id}:{t.revision}")
    else:
        last = trail.first()
        if (job.active or job.result != "error" or job.detail.get("phase") != "paused" or row.execution
                or p.get("paused") is not True or t.device or "vmos" in t.handover or slots.exists()
                or not last or last.event != event or last.who != user.username or last.note != f"{job_id}:{t.revision}"):
            raise denied
        p["paused"] = False
        pool.update(t)
        audit(user, "恢復自動管理", t, str(job_id))
    return job


def stop_test_run(user, tid, job_id, grant):
    from . import dispatch
    if (not settings.CLOUD or grant.user_id != user.pk or grant.tenant_id != tid
            or str(job_id) not in grant.job_ids):
        raise Problem("找不到此測試工作。", 404)
    with transaction.atomic():
        dispatch.lock()
        t = tenant_for(SimpleNamespace(user=user), tid, operate=True)
        job = Job.objects.select_for_update().filter(pk=job_id, tenant=t, actor=user, action__in=getattr(grant, "actions", ["run"])).first()
        if not job:
            raise Problem("找不到此測試工作。", 404)
        if job.active and job.stop != "stop":
            _cancel(user, t, job, "stop")
            job.refresh_from_db()
        return job


def _cancel(user, t, job, how):
    if (settings.CLOUD and job.action == "link" and not user.is_superuser
            and job.actor_id != user.pk):
        raise Problem("只有指定持有人可以停止引繼。", 403)
    if how not in ("stop", "finish") or not request_stop(job.pk, how):
        raise Problem("工作已結束或不能在本輪後停止。", 409)
    audit(user, "立即停止" if how == "stop" else "本輪後停止", t)


def recover():
    with transaction.atomic():
        for job in Job.objects.filter(active=True):
            job.active = False
            job.result = "error"
            msg = "上一次工作已中斷。"
            if job.action in ("run", "sync", "link", "events"):
                Tenant.objects.filter(pk=job.tenant_id).update(
                    phone_state={"state": "unknown", "time": stamp()}
                )
                msg += "請查看裝置狀態。"
            job.detail = {**job.detail, "message": msg}
            job.save()


def shutdown():
    global closing
    with gate:
        closing = True
        items = list(registry.values())
        for runner, _ in items:
            runner.stop.set()
    for _, thread in items:
        thread.join()
