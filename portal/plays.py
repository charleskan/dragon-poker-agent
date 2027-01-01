from drapo.policy import LABELS

MAX_PLAYS = 64
TACTICS = ("rank", "skill", "protect_skill", "keep_mini", "complete_run")
SKILLS = ("unknown", "none", "attack", "heal", "fusion")


def _valid(row):
    if type(row) is not dict:
        return False
    if not all(type(row.get(k)) is int and 0 < row[k] <= 2**31 - 1 for k in ("round", "seq", "slot")):
        return False
    hand, field, enabled = (row.get(k) for k in ("hand", "field", "enabled"))
    if not all(type(v) is list and len(v) <= 4 for v in (hand, field, enabled)):
        return False
    if len(hand) != 4 or row["slot"] > 4 or row.get("rank") != hand[row["slot"] - 1]:
        return False
    if not all(type(c) is str and c in (*LABELS[1:], "?") for c in hand + field):
        return False
    if not all(type(i) is int and 1 <= i <= 4 for i in enabled) or len(set(enabled)) != len(enabled):
        return False
    if enabled and row["slot"] not in enabled:
        return False
    if row.get("outcome") not in ("seen_on_field", "unverified", "unknown"):
        return False
    strategy, reason = row.get("strategy"), row.get("reason")
    if strategy == "recovery_agent":
        return reason == strategy and not enabled
    if strategy == "guided":
        return reason == strategy and 0 < len(enabled) < 4 and row["outcome"] == "unknown"
    if strategy == "unknown":
        return reason == strategy and row["outcome"] == "unknown"
    return (len(enabled) == 4 and "?" not in hand + field and len(set(hand)) == 4
            and (strategy == "policy" and reason == "rank" or strategy == "tactics" and reason in TACTICS))


def _confirmation(row, reason):
    elapsed = row.get("after_ack_ms")
    attempts = row.get("confirmation_attempts")
    gap = row.get("max_observation_gap_ms")
    if (reason in ("timer_elapsed", "no_confirmation", "hand_changed") and type(elapsed) is int and 0 <= elapsed <= 600_000
            and type(attempts) is int and 0 <= attempts <= 1024 and type(gap) is int and 0 <= gap <= elapsed):
        result = dict(confirmation_reason=reason, after_ack_ms=elapsed, confirmation_attempts=attempts,
                      max_observation_gap_ms=gap)
        if reason != "hand_changed" and "confirmation_stages" not in row and not (attempts and "confirmation_stage" in row):
            return result
        from drapo.vision import CONFIRMATION_STAGES
        if attempts and row.get("confirmation_stage") in CONFIRMATION_STAGES:
            result["confirmation_stage"] = row["confirmation_stage"]
        stages = row.get("confirmation_stages")
        same, changed = row.get("same_board_frames"), row.get("changed_board_frames")
        deadline, reconnected = row.get("deadline_no_board"), row.get("confirmation_reconnected")
        if (type(stages) is list and len(stages) == len(CONFIRMATION_STAGES)
                and all(type(n) is int and 0 <= n <= attempts for n in stages) and sum(stages) <= attempts
                and all(type(n) is int and 0 <= n <= 1024 for n in (same, changed))
                and type(deadline) is bool and type(reconnected) is bool and not (reason == "timer_elapsed" and deadline)):
            deepest = next((k for k, n in zip(reversed(CONFIRMATION_STAGES), reversed(stages)) if n), None)
            if deepest == result.get("confirmation_stage"):
                result.update(same_board_frames=same, changed_board_frames=changed, confirmation_stages=stages.copy(),
                              deadline_no_board=deadline, confirmation_reconnected=reconnected)
        if reason == "hand_changed" and (not result.get("changed_board_frames") or deadline is not False
                                         or row.get("confirmation_stage") != result.get("confirmation_stage")):
            return {}
        return result
    return {}


def _probe_frame(frame):
    return (type(frame) is dict and frame.keys() == {"ticks", "cpu_only", "skills"}
            and (frame["ticks"] is None or type(frame["ticks"]) is int and 0 <= frame["ticks"] <= 7)
            and type(frame["cpu_only"]) is bool and type(frame["skills"]) is list and len(frame["skills"]) == 4
            and all(type(s) is str and s in SKILLS for s in frame["skills"]))


def _input_timing(row):
    result = {k: row[k] for k in ("cue_ticks", "commit_ticks") if type(row.get(k)) is int and 0 <= row[k] <= 7}
    start, ack = row.get("input_start_ms"), row.get("input_ack_ms")
    if type(start) is int and type(ack) is int and 0 <= start <= ack <= 2**31 - 1:
        result.update(input_start_ms=start, input_ack_ms=ack)
        motion = row.get("hand_motion")
        if type(motion) is list and len(motion) == 2 and all(type(n) is int and 0 <= n <= 255 for n in motion):
            result["hand_motion"] = motion.copy()
        if type(y := row.get("marker_y")) is int and 0 <= y < 1200:
            result["marker_y"] = y
            probe = row.get("marker_probe")
            if not 828 <= y <= 840 and type(probe) is list and len(probe) == 2 and all(map(_probe_frame, probe)):
                result["marker_probe"] = [dict(f, skills=f["skills"].copy()) for f in probe]
    return result


def _marker_after(row, play, elapsed):
    probe, after = play.get("marker_probe"), row.get("marker_after")
    if (not probe or type(after) is not list or len(after) > 20
            or type(elapsed) is not int or elapsed < 0):
        return {}
    previous = -500
    for pair in after:
        if (type(pair) is not list or len(pair) != 2 or type(pair[0]) is not int or type(pair[1]) is not int
                or not previous + 500 <= pair[0] <= min(elapsed, 10000) or not 0 <= pair[1] <= 7):
            return {}
        previous = pair[0]
    return {"marker_after": [pair.copy() for pair in after]}


def _hand_after(after, elapsed):
    if type(after) is not list or len(after) > 3 or type(elapsed) is not int or elapsed < 0:
        return {}
    previous = -500
    for sample in after:
        if type(sample) is not list or len(sample) != 4:
            return {}
        ms, slot, others, field = sample
        if (type(ms) is not int or not previous + 500 <= ms <= min(elapsed, 10000)
                or type(slot) is not str or slot not in ("same", "other", "unknown")
                or others is not None and type(others) is not bool or type(field) is not bool):
            return {}
        previous = ms
    return {"hand_after": [sample.copy() for sample in after]}


def _tick_observations(row, play):
    samples, minimum, drop = row.get("tick_samples"), row.get("tick_min"), row.get("tick_drop_ms")
    if "input_ack_ms" not in play:
        return {}
    elapsed = row.get("after_ack_ms", 10000)
    result = _marker_after(row, play, elapsed)
    if (play.get("outcome") == "seen_on_field" and "after_ack_ms" in row
            and type(elapsed) is int and 0 <= elapsed <= 10000):
        result["after_ack_ms"] = elapsed
    if play.get("round") == 1 and "hand_after" in row:
        result.update(_hand_after(row["hand_after"], elapsed))
    if "after_ack_ms" in result or (play.get("outcome") == "unverified"
                                    and type(row.get("after_ack_ms")) is int and 0 <= elapsed <= 600_000):
        last, blocked, same = row.get("last_same_ms"), row.get("blocked_ms"), row.get("blocked_same_board")
        if type(last) is int and 0 <= last <= min(elapsed, 10000):
            result["last_same_ms"] = last
        if (type(blocked) is int and 0 <= blocked <= min(elapsed, 10000) and type(same) is bool
                and (not same or blocked <= result.get("last_same_ms", -1))):
            result.update(blocked_ms=blocked, blocked_same_board=same)
            if type(ticks := row.get("blocked_ticks")) is int and 0 <= ticks <= 7:
                result["blocked_ticks"] = ticks
    if type(samples) is not int or not 0 <= samples <= 2**31 - 1:
        return result
    if not samples:
        return dict(result, tick_samples=0)
    if type(minimum) is not int or not 0 <= minimum <= 7:
        return result
    result.update(tick_samples=samples, tick_min=minimum)
    if (type(drop) is int and type(elapsed) is int and 0 <= drop <= min(elapsed, 10000)
            and minimum < play.get("commit_ticks", 7) and ("commit_ticks" in play or samples >= 2)):
        result["tick_drop_ms"] = drop
    return result


def _record_first_return(row, play):
    returned, after = row.get("first_return_ms"), play.get("hand_after")
    if (type(returned) is int and after and after[0][1:] == ["unknown", True, False]
            and "after_ack_ms" in play and after[0][0] < returned <= play.get("last_same_ms", -1)
            <= min(play["after_ack_ms"], 10000)):
        play["first_return_ms"] = returned


def safe_plays(rows):
    if type(rows) is not list:
        return []
    result = []
    for row in rows[-MAX_PLAYS:]:
        if not _valid(row):
            continue
        item = {k: row[k] for k in ("round", "seq", "hand", "field", "enabled", "slot", "rank",
                                    "strategy", "reason", "outcome")}
        if row["strategy"] in ("policy", "tactics"):
            item.update(_input_timing(row))
            if row["outcome"] in ("seen_on_field", "unverified"):
                item.update(_tick_observations(row, item))
        if row["outcome"] == "unverified":
            item.update(_confirmation(row, row.get("confirmation_reason")))
        _record_first_return(row, item)
        if row.get("team") in ("cpu", "mixed", "human"):
            item["team"] = row["team"]
        skills = row.get("skills")
        if type(skills) is list and len(skills) == 4 and all(s in SKILLS for s in skills):
            item["skills"] = skills
        protected = row.get("protected")
        if type(protected) is list and len(protected) <= 4 and all(type(i) is int and 1 <= i <= 13 for i in protected):
            item["protected"] = protected
        for key in ("cpu_only", "low_hp", "fusion_target"):
            if type(row.get(key)) is bool:
                item[key] = row[key]
        result.append(item)
    return result


class PlayTrace:
    def __init__(self, offset, sent):
        self.offset = offset
        self.round = offset + 1
        self.seq = sent
        self.team = None
        self.pending = None
        self.slots = set()

    def record(self, detail, data):
        if "round_start" in data or "returned" in data or "victory" in data:
            if "round_start" in data:
                self.round = self.offset + data["round_start"]
            elif "returned" in data and type(data.get("results")) is int:
                self.round = self.offset + data["results"] + 1
            self.pending = None
            self.slots.clear()
        elif data.get("play") in ("seen_on_field", "unverified"):
            slot = data.get("slot")
            if self.pending and type(slot) is int and self.pending["slot"] == slot:
                self.pending["outcome"] = data["play"]
                if data.get("hand") == self.pending["hand"]:
                    self.pending.update(_tick_observations(data, self.pending))
                    if data["play"] == "unverified":
                        self.pending.update(_confirmation(data, data.get("reason")))
                    _record_first_return(data, self.pending)
            self.pending = None
            self.slots.clear()
        if not data.get("sent") or "pick" not in data:
            return
        self.seq += 1
        self.pending = None
        try:
            clean = safe_plays([self.choice(data)])
        except (LookupError, TypeError, ValueError):
            clean = []
        if not clean:
            detail["plays_truncated"] = True
            self.slots.update((1, 2, 3, 4))
            return
        row = clean[0]
        plays = detail.setdefault("plays", [])
        plays.append(row)
        if len(plays) > MAX_PLAYS:
            del plays[:-MAX_PLAYS]
            detail["plays_truncated"] = True
        if row["strategy"] in ("policy", "tactics", "recovery_agent"):
            slot = row["slot"]
            if slot not in self.slots:
                self.pending = row
            self.slots.add(slot)

    def choice(self, data):
        pick = data["pick"]
        reason = data.get("reason")
        enabled = list(data.get("enabled", ()))
        if reason == "recovery_agent":
            strategy = reason
        elif 0 < len(enabled) < 4:
            strategy = reason = "guided"
        elif reason in TACTICS:
            strategy = "tactics"
        elif reason is None and len(enabled) == 4 and "score" in pick:
            strategy, reason = "policy", "rank"
        else:
            strategy = reason = "unknown"
        row = dict(round=self.round, seq=self.seq, hand=data["hand"], field=data["field"], enabled=enabled,
                   slot=pick["slot"], rank=pick["rank"], strategy=strategy, reason=reason, outcome="unknown",
                   team=data.get("team", self.team) if strategy != "recovery_agent" else None)
        if data.get("sent") is True and strategy in ("policy", "tactics"):
            row.update(_input_timing(data))
        if situation := data.get("situation"):
            row.update(skills=list(situation["skills"]), protected=list(situation["protected"]),
                       cpu_only=situation["cpu_only"], low_hp=situation["low_hp"], fusion_target=situation["fusion_target"])
        return row
