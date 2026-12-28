import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import cv2 as cv
import httpx
import numpy as np

from drapo.skills import SkillReader
from drapo.stamina import text_lines
from drapo.vision import Reader
from portal.vmos import Inventory, device_key
from portal.vmos_hud import read_stats
from scripts.vmos_preflight import load_keys

READER = Path(__file__).resolve().parents[1] / "Drapo.app/Contents/MacOS/ReadText"


class Halt(Exception):
    pass


def require(test, why):
    if not test:
        raise Halt(why)


def save(path, state):
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temp:
        json.dump(state, temp)
        temp.flush()
        os.fsync(temp.fileno())
    Path(temp.name).replace(path)


def decode(data):
    frame = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
    require(frame is not None and frame.shape == (1200, 540, 3), "screen_size")
    return frame


def matches(a, b, threshold):
    return cv.matchTemplate(a, b, cv.TM_CCOEFF_NORMED)[0, 0] > threshold


def read(frame, digits=False):
    return text_lines(cv.imencode(".png", frame)[1].tobytes(), reader=READER, digits=digits)


def balance(frame):
    stats = read_stats(frame)
    stones = stats.get("stones")
    require(type(stones) is int, "stones_unclear")
    if "stp" in stats:
        return dict(stp=stats["stp"], maximum=stats["capacity"], stones=stones)
    strip = frame[82:98, 182:298]
    for contrast in (False, True):
        readings = []
        for channel in (1, 0):
            band = strip[:, :, channel]
            if contrast:
                bg = np.percentile(band, 40, axis=1, keepdims=True)
                band = np.clip((band - bg - 12) * 2.6, 0, 255)
            part = np.pad(np.uint8(255 - band), ((6, 6), (12, 12)), constant_values=255)
            digits = read(cv.resize(part, None, fx=6, fy=6, interpolation=cv.INTER_CUBIC), True)
            rows = [r["text"].replace(" ", "") for r in digits if r["confidence"] > .8]
            values = [v for v in rows if re.fullmatch(r"(?:0|[1-9][0-9]{0,3})/[1-9][0-9]{0,3}", v)]
            if len(values) != 1:
                break
            readings.append(values[0])
        if len(readings) == 2 and readings[0] == readings[1]:
            current, maximum = map(int, readings[0].split("/"))
            return dict(stp=current, maximum=maximum, stones=stones)
    raise Halt("stp_unclear")


def norm(value):
    return re.sub(r"[\W_]", "", value)


def visible_tiers(frame, stages):
    levels = {}
    for stage in stages:
        if stage.get("event") and stage.get("level"):
            levels.setdefault(norm(stage["level"]), []).append(stage)
    rows = [(norm(r["text"]), r["y"]) for r in read(frame) if 244 < r["x"] and 155 < r["y"] < 1098]
    strip = frame[185:1098, 272:419]
    costs = read(cv.resize(strip, None, fx=2, fy=2, interpolation=cv.INTER_CUBIC))
    amounts = rows + [(norm(r["text"]), r["y"] * len(strip) / 1200 + 185) for r in costs]
    found = []
    for name, y in rows:
        candidates = levels.get(name)
        if not candidates or len(candidates) != 1:
            continue
        stage = candidates[0]
        item = dict(id=stage["id"], level=stage["level"][:80])
        price = rf"STP(?:最大)?{stage['stp']}消費(?:全[0-9]+戦)?"
        if any(25 < y2 - y < 65 and re.fullmatch(price, s) for s, y2 in amounts):
            item["stp"] = stage["stp"]
        clears = [int(m[1]) for s, y2 in rows if 62 < y2 - y < 99 and (m := re.fullmatch(r"クリアー?回数([0-9]+)回", s))]
        if len(clears) == 1:
            item["clears"] = clears[0]
        if len(item) > 2:
            found.append(item)
    return found[:10]


def choose(frame, base, stage):
    rows = read(frame)

    def find(label, low, high):
        hits = [r for r in rows if low < r["y"] < high and norm(r["text"]) == norm(label)]
        return hits[0] if len(hits) == 1 else None

    if find("スタミナ不足", 490, 550):
        require(any(norm(r["text"]) == norm(stage["level"]) for r in read(frame[150:190, 88:445])),
                "stage_changed")
        yes, no = find("YES", 640, 711), find("NO", 640, 711)
        require(yes and no and no["x"] < 240 < yes["x"] and abs(yes["y"] - no["y"]) < 12,
                "unrecognized_shortage")
        if (find("1日全回復無料残り1回", 540, 575) and find("スタミナを全回復させて", 575, 600)
                and find("ダンジョンを開始します", 600, 620) and find("よろしいですか", 620, 645)):
            return "free", yes
        require(find("スタミナがありません", 560, 601) and find("スタミナを回復させますか", 598, 637),
                "unrecognized_shortage")
        return "shortage", yes
    if find(stage["level"], 125, 230):
        ok = find("OK", 560, 770)
        require(ok and ok["x"] > 300 and all(find(name, ok["y"] - 16, ok["y"] + 16)
                for name in ("デッキ選択", "キャンセル")), "unrecognized_intro")
        return "intro", ok
    row = find(stage["level"], 245, 1048)
    require(row and matches(frame[266:1048, 266:526], base[266:1048, 266:526], .96)
            and any(0 < r["y"] - row["y"] < 70 and f"STP最大{stage['stp']}消費" in norm(r["text"])
                    for r in rows), "unrecognized_view")
    return "tier", row


class Phone:
    def __init__(self, directory, job, base):
        self.inventory = Inventory(*load_keys(directory / "vmos.env"))
        created = datetime.fromisoformat(job["created"].replace("Z", "+00:00")).timestamp() * 1000
        pads = [p for p in self.api("userPadList") if p.get("countryCode") == "HK"
                and p.get("configName") == "V08" and p.get("androidVersion") == "13"
                and p.get("status") == 1 and p.get("shareStatus") == "not_sharing"
                and p.get("isTrialEquipment") is False and p["createTime"] <= created
                and p["signExpirationTime"] > time.time() * 1000
                and p["signExpirationTime"] - p["createTime"] == 86400000]
        require(len(pads) == 1, "daily_phone_ambiguous")
        self.device = device_key(pads[0])
        self.code = pads[0]["padCode"]
        self.base = base
        info, = self.api("getLongGenerateUrl", padCodes=[self.code], format="jpg",
                         width="540", height="1200", quality=90)
        url = urlsplit(info["url"])
        require(info["success"] and info["padCode"] == self.code and url.scheme == "https"
                and url.hostname.endswith((".armcloud.net", ".vmoscloud.com")), "screen_unavailable")
        self.url = info["url"]

    def api(self, method, **data):
        return self.inventory._request(method, "POST", json.dumps(data, separators=(",", ":")))

    def capture(self):
        response = httpx.get(self.url, timeout=12, trust_env=False, follow_redirects=False)
        require(response.status_code == 200 and response.content.startswith(b"\xff\xd8\xff"), "screen_unavailable")
        return decode(response.content)

    def frame(self):
        frame = self.capture()
        require(matches(frame[43:80, 15:126], self.base[43:80, 15:126], .96), "role_changed")
        return frame

    def touch(self, row):
        x, y = (int(row[k] + row[s] / 2) for k, s in (("x", "w"), ("y", "h")))
        result, = self.api("simulateTouch", padCodes=[self.code], width=540, height=1200, pointCount=1,
                           positions=[dict(actionType=a, x=x, y=y, nextPositionWaitTime=68 if a == 0 else 0)
                                      for a in (0, 1)])
        require(result["padCode"] == self.code and result["dispatchCode"] == 200, "dispatch_unconfirmed")
        return result["taskId"]

    def completed(self, task):
        for _ in range(6):
            detail, = self.api("padTaskDetail", taskIds=[task])
            require(detail["padCode"] == self.code and str(detail["taskId"]) == str(task), "task_mismatch")
            if detail["taskStatus"] == 3:
                return True
            require(detail["taskStatus"] in (1, 2, 9), "task_failed")
            time.sleep(.6)
        return False


def check(call, job_id, stage_id):
    status = call("get_test_diagnostics")
    require(status.get("blockers") == [] and status.get("recent"), "not_available")
    job = status["recent"][0]
    require(job["job_id"] == job_id and job["id"] == stage_id and job["active"] is False
            and job["phase"] == "off" and job["result"] == "incomplete" and job["victories"] == 0, "job_changed")


def attach(call, result, state, path):
    resumed = call("start_test_run", stage_id=state["stage"], nonce=state["nonce"], rounds=1)
    require(resumed.get("job_id") and resumed.get("id") == state["stage"]
            and resumed["job_id"] != result["source_job"]
            and result.get("candidate", resumed["job_id"]) == resumed["job_id"], "resume_unconfirmed")
    state["job_id"] = result["job_id"] = resumed["job_id"]
    result["status"] = "battle_attached"
    result.pop("current", None)
    save(path, state)
    return result


def handoff(phone, call, stage, result, state, path):
    reader, skills = Reader(), SkillReader()
    for _ in range(14):
        frame = phone.capture()
        hud = skills.battle_indicators(frame)
        if reader.read(frame) or (hud.get("sp_label", 0) >= .90 and hud.get("cpu_seats", 0) >= 2):
            check(call, result["source_job"], stage["id"])
            state["attaching"] = True
            save(path, state)
            return attach(call, result, state, path)
        if matches(frame[43:80, 15:126], phone.base[43:80, 15:126], .96):
            result["current"] = balance(frame)
            if result["current"]["stp"] > state["before"]["stp"] + 1:
                result["refill_observed"] = True
            elif state["sent"][-1] == "shortage" and not state.get("attaching"):
                return None
        time.sleep(.65)
    raise Halt("verify_departure")


def menu_frame(call, job):
    last = job["incidents"][0]
    victory = last["phase"] == "results" and job.get("victories") == 1 and job.get("result") == "success"
    require((last["phase"] == "menu" or victory) and last["has_image"], "no_menu_reference")
    ref = call("get_job_screenshot", job_id=job["job_id"], incident_id=last["incident_id"])
    return decode(ref["jpeg"])


def outcome(call, result, state, path):
    run = call("get_job_log", job_id=state["job_id"])
    require(run.get("job_id") == state["job_id"], "resume_unconfirmed")
    result.update({k: run[k] for k in ("active", "result", "victories", "id") if k in run})
    if run["active"]:
        return dict(result, status="battle_attached")
    if "cost" not in state:
        costs = [s["stp"] for s in call("get_test_scope").get("stages", []) if s["id"] == run["id"]]
        require(len(costs) == 1, "stage_unavailable")
        state.update(cost=costs[0], stage=run["id"])
        save(path, state)
    if "after" not in state:
        original = call("get_job_log", job_id=result["source_job"])
        require(original["id"] == run["id"] and run["count"] == 1, "stage_changed")
        before, after = menu_frame(call, original), menu_frame(call, run)
        require(matches(before[43:80, 15:126], after[43:80, 15:126], .96), "role_changed")
        state["after"] = result["after"] = balance(after)
        save(path, state)
    before, after = state["before"], state["after"]
    result["refill_observed"] = (after["maximum"] == before["maximum"] and
                                 after["stp"] >= before["maximum"] - state["cost"] and
                                 after["stp"] > before["stp"] + 1)
    result["stone_delta"] = after["stones"] - before["stones"]
    expected = {"free": 0, "stone": -1}.get(state["sent"][-1])
    require(result["refill_observed"] and result["stone_delta"] == expected, "check_balance")
    return dict(result, status="recovered")


def recover(call, directory, job_id, nonce, use_stone):
    path = directory / f"stp-{job_id}.json"
    result = dict(source_job=job_id, nonce=nonce)
    try:
        state = json.loads(path.read_text()) if path.exists() else dict(nonce=nonce, sent=[])
        require(state["nonce"] == nonce, "use_original_nonce")
        result.update({k: state[k] for k in ("before", "after", "sent", "job_id") if k in state})
        if "job_id" in result:
            return outcome(call, result, state, path)
        if state.get("attaching"):
            recent = call("get_test_diagnostics").get("recent", [])
            require(recent, "resume_unconfirmed")
            if recent[0].get("job_id") != job_id:
                require(len(recent) > 1 and recent[1]["job_id"] == job_id and recent[0]["id"] == state["stage"]
                        and recent[0]["action"] == "run" and recent[0]["count"] == 1, "resume_unconfirmed")
                result["candidate"] = recent[0]["job_id"]
                require(use_stone and recent[0]["active"], "resume_unconfirmed")
                return attach(call, result, state, path)
        job = call("get_job_log", job_id=job_id)
        require(job.get("action") == "run" and job.get("count") == 1 and job.get("incidents"), "not_single_run")
        require(job.get("sent") == 0 and job.get("done") == 0 and job.get("usage_total", {}).get("battle_ms") == 0
                and all(row.get("phase") not in ("battle", "results") for row in job["incidents"]),
                "battle_already_started")
        check(call, job_id, job["id"])
        scope = call("get_test_scope")
        require(scope.get("all_stages") and scope.get("sync_role") and scope.get("original_device_available"),
                "original_device_unavailable")
        stages = [s for s in scope["stages"] if s["id"] == job["id"] and not s.get("expired") and not s.get("unlock")]
        require(len(stages) == 1 and stages[0]["stp"] > 0, "stage_unavailable")
        stage = stages[0]
        base = menu_frame(call, job)
        if norm(stage["title"]) not in norm(stage["level"]):
            require(any(row["id"] == stage["id"] and row.get("stp") == stage["stp"]
                        for row in visible_tiers(base, scope["stages"])), "need_full_stage_name")
        require(state.setdefault("stage", stage["id"]) == stage["id"]
                and state.setdefault("cost", stage["stp"]) == stage["stp"], "stage_changed")
        phone = Phone(directory, job, base)
        require(state.setdefault("device", phone.device) == phone.device, "device_changed")
        result["sent"] = state["sent"]
        for _ in range(6):
            if state.get("task"):
                require(phone.completed(state["task"]), "task_pending")
                state.pop("task")
                save(path, state)
                time.sleep(1.5)
            require(not state.get("uncertain"), "dispatch_unconfirmed")
            previous = state["sent"][-1] if state["sent"] else None
            if previous in ("shortage", "free", "stone"):
                require(use_stone, "inspect_only")
                resumed = handoff(phone, call, stage, result, state, path)
                if resumed:
                    return resumed
            frame = phone.frame()
            current = balance(frame)
            result["current"] = current
            require(0 <= current["stp"] < stage["stp"] <= current["maximum"], "check_recovery")
            step, row = choose(frame, phone.base, stage)
            result["view"] = step
            allowed = {None: ("tier", "intro", "shortage"), "tier": ("intro", "shortage"),
                       "intro": ("shortage",), "shortage": ("free", "stone")}
            require(step in allowed.get(previous, ()), "unexpected_transition")
            require(use_stone, "inspect_only")
            if step in ("shortage", "free", "stone"):
                state["before"] = result["before"] = current
            start = time.monotonic()
            fresh = phone.frame()
            require(matches(frame[125:1070], fresh[125:1070], .98) and balance(fresh) == current, "screen_changed")
            check(call, job_id, stage["id"])
            require(time.monotonic() - start < 3, "screen_stale")
            state["sent"].append(step)
            state["uncertain"] = True
            save(path, state)
            state["task"] = phone.touch(row)
            state.pop("uncertain")
            save(path, state)
        raise Halt("inspect_screen")
    except Halt as exc:
        result["status"] = str(exc)
    except Exception as exc:
        result["error"] = type(exc).__name__
    return result
