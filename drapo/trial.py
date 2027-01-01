import re


_RETURN_SCREEN = ("session", "foreground", "identity", "stale", "frame", "fields", "panel", "battle",
                  "marker", "ocr", "sensitive", "credentials", "conflict", "charge", "account", "symbol",
                  "symbol_joined", "unsafe_text", "prompt", "results", "error")
_RETURN_PAIR = ("sequence", "interval", "anchor", "no_split_match", "menu_header", "menu")
_RETURN_SPLIT = ("target", "side_cross", "retry_side", "next_side")
RETURN_PRE_STATES = frozenset("pre_" + k for k in (*_RETURN_SCREEN, *_RETURN_PAIR, *_RETURN_SPLIT, "motion", "model"))
RETURN_LOCKED_STATES = frozenset("locked_" + k for k in (*_RETURN_SCREEN, *_RETURN_SPLIT))
RETURN_POST_STATES = frozenset("post_" + k for k in (*_RETURN_SCREEN, *_RETURN_PAIR, "unchanged"))
RETURN_STATES = frozenset((
    "checking", "already_menu", "returned", "session", "foreground", "identity", "unsafe", "changed",
    "target", "model", "claim", "claimed", "ack", "unverified", *RETURN_PRE_STATES, *RETURN_LOCKED_STATES,
    *RETURN_POST_STATES,
))
SPLIT_REVIEW = {
    "split_mark": ("multiple", "standalone", "prefix", "merged", "uncertain"),
    "split_region": ("controls", "resource", "body", "unknown"),
    "split_isolation": ("contact", "adjacent", "separate", "unknown"),
    "split_slot": ("icon", "shape", "none", "unknown"),
    "split_extra": ("prompt", "retry_conflict", "other", "none"),
}


REFILL_PANEL_ERRORS = {
    "empty": "未找到回體完成提示框。",
    "multiple": "出現多個回體完成提示框。",
    "rectangles": "回體完成提示出現輸入欄。",
    "geometry": "回體完成提示框位置不符。",
    "controls": "回體完成提示控制不符。",
}
REFILL_PRECHECKS = ("source", "identity", "panel", "changed", "first_review", *REFILL_PANEL_ERRORS)
_DISMISSAL = "未能確認唯一免費關閉方式，沒有操作。"
REFILL_DISMISSALS = {
    "dismissal": _DISMISSAL,
    "dismiss_frame": _DISMISSAL + "觀測幀或連線已改變。",
    "dismiss_session": _DISMISSAL + "決策來源不符。",
    "dismiss_semantics": _DISMISSAL + "關閉意圖與目標不符。",
    "dismiss_panel": _DISMISSAL + "完成提示框不符。",
    "dismiss_identity": _DISMISSAL + "角色未核實。",
    "dismiss_title": _DISMISSAL + "關卡標題改變。",
    "dismiss_region": _DISMISSAL + "提示內容改變。",
    "dismiss_bounds": _DISMISSAL + "目標位置不符。",
    "dismiss_target": _DISMISSAL + "目標內容不符。",
    "dismiss_control": _DISMISSAL + "關閉按鈕不符。",
    "dismiss_control_changed": _DISMISSAL + "紅色區塊已改變。",
    "dismiss_header": _DISMISSAL + "未能核對標題與回體完成句。",
    "dismiss_control_message": _DISMISSAL + "任意點按與可見按鈕衝突。",
    "dismiss_control_point": _DISMISSAL + "落點不在關閉按鈕內。",
}


_SCAN_GROUPS = ("scan_new_", "scan_repeat_", "scan_action_", "scan_other_", "scan_same_", "scan_changed_")
_SCAN_METRICS = ("calls", "unpriced", "micro_usd")
SCAN_COST_KEYS = tuple(group + metric for group in _SCAN_GROUPS for metric in _SCAN_METRICS) + ("scan_candidates",)


def scan_costs(row):
    if type(row) is not dict or not all(type(row.get(k)) is int and 0 <= row[k] < 2**31
                                       for k in (*_SCAN_METRICS, *SCAN_COST_KEYS)):
        return {}
    if not row["scan_same_calls"] + row["scan_changed_calls"] <= row["scan_candidates"] <= row["scan_action_calls"]:
        return {}
    groups = {g: tuple(row[g + m] for m in _SCAN_METRICS) for g in ("", *_SCAN_GROUPS)}
    if not any(groups[g][0] for g in _SCAN_GROUPS[:4]):
        return {}
    for parent, children in (("", _SCAN_GROUPS[:4]), ("scan_action_", _SCAN_GROUPS[4:])):
        groups[parent + "residual"] = tuple(n - sum(groups[g][i] for g in children)
                                             for i, n in enumerate(groups[parent]))
    if any(not 0 <= unknown <= calls or cost < 0 or calls == unknown and cost
           for calls, unknown, cost in groups.values()):
        return {}
    return {k: row[k] for k in SCAN_COST_KEYS}


def revisit_evidence(status, steps, stage=None):
    counts = {"advanced": (2, 3), "unchanged": (2, 3), "conflict": (2, 3),
              "unreadable": (0, 2, 3), "skipped": (0,), "uncertain": (0, 1, 2, 3)}
    if type(status) is not str or type(steps) is not int or steps not in counts.get(status, ()):
        return
    result = dict(status=status, steps=steps)
    if (status in ("skipped", "uncertain", "unreadable") and type(stage) is str and stage in (
            "scope", "review", "sample", "path", "return", "time", "read", "auth", "frame", "safe",
            "match", "tap", "layout", "finish")):
        result["stage"] = stage
    return result


SAMPLED_PAIRS = ("none", "clear", "defeat", "unknown", "words", "conflict", "direction", "hud", "blocked", "error")


def reward_caption_evidence(caption, samples):
    if type(caption) is not str or type(samples) is not int:
        return False
    if caption == "no_anchor":
        return samples == 0
    if caption == "short":
        return 0 <= samples <= 1
    return caption in ("none", "single", "clear_pair", "defeat_pair", "conflict", "error") and 2 <= samples <= 5


def _digest(value):
    return type(value) is str and re.fullmatch("[a-f0-9]{64}", value)


def trial_evidence(action, data, *, allowed=None, settled=False):
    from .jev import MODEL as jev
    from .vision_agent import MODEL as vision

    if action not in ("events", "run") or type(data) is not dict or not _digest(data.get("worker_version")):
        return {}
    scan = action == "events"
    memory = data.get("memory_start")
    keys = {"game_version", "jev", "vision", "hints", "loaded", "available"}
    groups = ("seen", "listed")
    if scan:
        if type(memory) is dict and "specific" in memory:
            groups += ("specific", "cached")
        keys.update(("scan_cache", *groups))
    if (type(memory) is not dict or memory.keys() != keys or memory["jev"] != jev or memory["vision"] != vision
            or type(memory["game_version"]) is not str or not re.fullmatch("[1-9][0-9]{0,9}", memory["game_version"])
            or type(memory["hints"]) is not bool or not _digest(memory["loaded"]) or not _digest(memory["available"])):
        return {}
    if not scan:
        return {"memory_start": memory} if type(data.get("count")) is int and data["count"] == 1 else {}
    if not _digest(memory["scan_cache"]):
        return {}
    for group in groups:
        hits = memory[group]
        if (type(hits) is not list or len(hits) > 512
                or not all(_digest(family) for family in hits) or len(set(hits)) != len(hits)):
            return {}
    report = data.get("scan_observations")
    flags = ("home", "complete", "error")
    if report is None and allowed is not None:
        report = dict(home=False, complete=False, error=True, rows=[])
    if (type(report) is not dict or not all(type(report.get(k)) is bool for k in flags)
            or type(report.get("rows")) is not list or len(report["rows"]) > 512):
        return {}
    filtered = False
    if allowed is None:
        if type(report.get("filtered")) is not bool:
            return {}
        filtered = report["filtered"]
    rows, last = [], 0
    families = set(allowed.values()) if allowed is not None else None
    for index, row in enumerate(report["rows"], 1):
        if type(row) is not dict or not {"family", "stage", "access", "source"} <= row.keys():
            return {}
        stage, family = row["stage"], row["family"]
        if (not _digest(family) or row["source"] not in ("model", "cache", "unknown")
                or row["access"] not in ("open", "locked", "unknown")
                or stage is not None and (type(stage) is not str or not re.fullmatch("scan-[0-9a-f]{24}", stage))):
            return {}
        if allowed is not None:
            if family not in families or stage is not None and allowed.get(stage) != family:
                filtered = True
                continue
        else:
            index = row.get("ordinal")
            if type(index) is not int or not last < index <= 512 or not filtered and index != last+1:
                return {}
        last = index
        rows.append(dict(ordinal=index, family=family, stage=stage, source=row["source"], access=row["access"]))
    visible = {r["family"] for r in rows}
    complete = bool(settled and rows and not filtered and report["complete"] and report["home"] and not report["error"])
    return dict(memory_start={**memory, **{k: [f for f in memory[k] if f in visible] for k in groups}},
                scan_observations=dict(complete=complete, home=report["home"], error=report["error"],
                                       filtered=filtered, rows=rows))
