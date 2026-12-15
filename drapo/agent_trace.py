"""Per-attempt recording for offline rule review. No model or device operations."""

from base64 import b64decode, b64encode
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from time import monotonic
from uuid import UUID, uuid4


NAME = re.compile(r"\d{20}-[a-f0-9]{32}[.]jsonl")
VERSION = 1


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def picture(png):
    """Only accepts pre-masked PNG bytes. No filesystem paths in exports."""
    return "data:image/png;base64," + b64encode(png).decode("ascii")


class Trace:
    """A durable intent must exist before a command can be dispatched."""

    def __init__(self, folder, *, job, operation, reason, route, window, targets, png, mode, context):
        folder = Path(folder)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.is_symlink():
            raise OSError("Invalid trace folder")
        self.start = monotonic()
        self.id = uuid4().hex
        self.path = folder / (
            datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f") + "-" + self.id + ".jsonl"
        )
        self.closed = False
        self.outcome = None
        self.acknowledged = False
        self.add(
            "requested",
            version=VERSION,
            job=str(job),
            operation=operation,
            reason=reason,
            route=route,
            window=window,
            mode=mode,
            context=context,
            targets=targets,
            image=picture(png),
            sha256=hashlib.sha256(png).hexdigest(),
            provider="codex-proxy",
        )

    def add(self, event, **values):
        if self.closed:
            return
        entry = dict(
            case=self.id,
            event=event,
            at=timestamp(),
            elapsedMs=round((monotonic() - self.start) * 1000),
            **values,
        )
        flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW
        if event == "requested":
            flags |= os.O_CREAT | os.O_EXCL
        data = (
            json.dumps(entry, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode()
        with os.fdopen(os.open(self.path, flags, 0o600), "ab") as sink:
            sink.write(data)
            sink.flush()
            os.fsync(sink.fileno())
        if event == "ack":
            self.acknowledged = True

    def close(self, outcome, **values):
        if not self.closed:
            self.add("result", outcome=outcome, **values)
            self.closed = True
            self.outcome = outcome


def read_trace(path):
    """Return complete events only. A truncated tail cannot confirm a tap."""
    if (
        not NAME.fullmatch(path.name)
        or path.is_symlink()
        or not path.is_file()
        or path.stat().st_size > 1_000_000
    ):
        return None
    entries = []
    with path.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break
            item = json.loads(line)
            if not isinstance(item, dict) or item.get("case") != path.stem.split("-")[1]:
                return None
            entries.append(item)
    return summarize(entries)


def confirmed(first, events):
    """Reconstruct the selected target independently of the exported summary."""
    from .agent_input import ALLOWED, button_action

    if first["mode"] != "control":
        return False
    sequence = [r["event"] for r in events]
    hand = first["reason"] == "unreadable_turn"
    expected = ["decision", "validated", "dispatch", "ack"]
    if not hand:
        expected.append("changed")
    if sequence != [*expected, "result"]:
        return False
    decision, check, intent, ack = events[:4]
    result = events[-1]
    choice = decision["choice"]
    target = first["targets"].get(choice)
    if (
        not target
        or choice not in ALLOWED.get(decision["scene"], ())
        or type(intent["sequence"]) is not int
        or type(ack["sequence"]) is not int
        or intent["sequence"] != check["sequence"]
        or ack["sequence"] <= intent["sequence"]
    ):
        return False
    if hand:
        from .vision import Board

        if (
            result["outcome"] != "played"
            or decision["scene"] != "turn"
            or choice != "play_" + str(target)
            or check["slot"] != target
            or check["ticks"] < 3
            or check["turnAgeMs"] > 4100
            or abs(first["context"]["anchor"] - check["anchor"]) > 5
        ):
            return False
        action = Board((), (), check["anchor"], 0).swipe(target, *intent["size"])
    else:
        if (
            result["outcome"] != "resumed"
            or not result.get("next")
            or events[4]["sequence"] <= ack["sequence"]
            or intent["size"] != [1080, 2400]
            or first["reason"] != "menu_stalled"
            or decision["scene"] == "turn"
        ):
            return False
        box = check["box"]
        if len(box) != 4 or len(target) != 4 or max(abs(a - b) for a, b in zip(target, box)) > 4:
            return False
        action = button_action(box)
    return action == intent["action"]


def summarize(entries):
    """Validate the case and reconstruct it from its ordered events, including on import."""
    if not entries or entries[0].get("event") != "requested" or entries[0].get("version") != VERSION:
        return None
    first, *events = entries
    if (
        str(UUID(first["job"])) != first["job"]
        or not re.fullmatch("[a-f0-9]{32}", first["case"])
        or any(row.get("case") != first["case"] for row in events)
        or any(a["elapsedMs"] > b["elapsedMs"] for a, b in zip(entries, events))
    ):
        return None
    prefix = "data:image/png;base64,"
    image = first["image"]
    if (
        not image.startswith(prefix)
        or hashlib.sha256(b64decode(image[len(prefix) :], validate=True)).hexdigest() != first["sha256"]
    ):
        return None
    status = {row["event"]: row for row in events}
    result = status.get("result", {})
    intent = status.get("dispatch", {})
    reply = status.get("decision", {})
    ack = status.get("ack", {})
    action = intent.get("action")
    verified = bool(action and ack and confirmed(first, events))
    return {
        "id": first["case"],
        "job": first["job"],
        "at": first["at"],
        "reason": first["reason"],
        "operation": first["operation"],
        "mode": first["mode"],
        "route": first["route"],
        "scene": reply.get("scene"),
        "choice": reply.get("choice"),
        "latencyMs": reply.get("elapsedMs"),
        "action": action,
        "acknowledged": bool(ack),
        "verified": verified,
        "outcome": result.get("outcome", "pending"),
        "next": result.get("next"),
        "events": entries,
    }


def records(folder, *, job=None, before=None):
    folder = Path(folder)
    if not folder.is_dir() or folder.is_symlink():
        return
    for path in sorted(folder.glob("*.jsonl"), reverse=True):
        if before is not None and path.name >= before:
            continue
        try:
            data = read_trace(path)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            continue
        if data and (job is None or data["job"] == str(job)):
            yield path.name, data
