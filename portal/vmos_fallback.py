"""Screen public login frames locally. Only the calling state machine can authorize input."""
from dataclasses import dataclass
import re
from time import monotonic

import numpy as np

from drapo import vision_agent
from drapo.device import PACKAGE
from drapo.jev import Box, Decision, JevError
from drapo.jev_engine import model_image
from drapo.jev_screen import _still
from drapo.registration import Unrecognized, clean, recognize
from .jev_menu import point as menu_point, read_menu
from .menus import CHARGE, UNSAFE, protected_game
from .transfer_screen import CONTEXT, DENIED, TITLE, UNSAFE as ACCOUNT, rectangles
from .vmos_panels import download_point


@dataclass(frozen=True)
class Proposal:
    kind: str
    frame: object = None
    target: tuple | None = None
    source: str = "model"
    gesture: dict | None = None


_BLOCKED = "未能安全核對遊戲畫面，已停止操作。"


class _Rejected(JevError):
    def __init__(self, reason, *, called=True):
        self.reason, self.called = reason, called
        super().__init__(_BLOCKED)


def choose(phase, image, actions) -> Decision:
    """Use the secondary model only. Never pass the primary client's credentials."""
    if not isinstance(actions, (set, frozenset, list, tuple)) or not set(actions) <= {"transfer", "notice", "download"}:
        raise _Rejected("invalid", called=False)
    return _validate(vision_agent.decide(image, actions, phase=phase), actions)


def _validate(result, actions):
    if not isinstance(result, Decision) or result.choice not in (*actions, "wait", "stop"):
        raise _Rejected("invalid")
    if result.choice in actions:
        b = result.box
        if (not isinstance(b, Box) or not 0 <= b.left < b.right <= 1 or not 0 <= b.top < b.bottom <= 1
                or not .025 <= b.right - b.left <= .6 or not .008 <= b.bottom - b.top <= .095):
            raise _Rejected("invalid")
    return result


_YES = re.compile(r"OK|ダウンロード(?:する)?", re.I)
_START = re.compile(r"(?:touch|tap)(?:to|the)?(?:start|screen)|タッチしてスタート|ゲームスタート", re.I)


class _Blocked(Unrecognized):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(_BLOCKED)


def _require(ok, reason="protected"):
    if not ok:
        raise _Blocked(reason)


def _inspect(visit, frame, before):
    """Allow inspection by stage, without predicting the model's answer from OCR."""
    visit.check()
    im = frame.image
    _require(frame.package == PACKAGE and frame.seq == visit.sequence and im.shape == (1200, 540, 3)
             and im.dtype == np.uint8 and not rectangles(im))
    lease = visit.rental.lease
    _require(lease.get("restored") is True and not lease.get("imported")
             and not visit.runner.current.get("transferStep"), "blocked")
    if before:
        _require(visit.runner.vmos_transfer is True and not lease.get("transfer_sent")
                 and not lease.get("transfer_confirmed"))
    else:
        _require(lease.get("transfer_sent") is True and lease.get("transfer_confirmed") is True, "blocked")

    try:
        rows = recognize(im)
    except Unrecognized:
        raise _Blocked("ocr_unavailable") from None
    if not rows and (before or np.all(im == im[0, 0])):
        return None, rows
    if before:
        labels = [clean(r["text"]) for r in rows]
        body = "".join(s for s in labels if not TITLE.fullmatch(s))
        _require(not any(p.search(body) for p in (UNSAFE, ACCOUNT, CONTEXT, DENIED)))
        _require(_START.search(body) and sum(bool(TITLE.fullmatch(s)) for s in labels) == 1)
        actions = {"transfer"}
    else:
        _require(not protected_game(rows))
        actions = {"tap", "home"}
        if visit.runner.vmos_download is True and not lease.get("download_sent"):
            actions.add("download")
    visit.phone.check_game()
    shown = re.findall(rb"\bmInputShown=(\S+)", visit.phone.cmd("shell", "dumpsys", "input_method"))
    _require(shown, "keyboard_unavailable")
    _require(all(v == b"false" for v in shown), "keyboard")
    visit.check()
    _require(0 <= monotonic() - frame.captured <= 8, "stale")
    return actions, rows


def _label(rows, pattern, point):
    return any(pattern.fullmatch(clean(r["text"])) and r["confidence"] >= .65
               and r["x"] <= point[0] < r["x"] + r["w"] and r["y"] <= point[1] < r["y"] + r["h"]
               for r in rows)


def _download(image, rows, point):
    """Recognize the effect that consumes the one-time download authorization."""
    known = download_point(image)
    if known and all(abs(a-b) <= 12 for a, b in zip(known, point)):
        return True
    body = "".join(clean(r["text"]) for r in rows)
    if "ダウンロード" in body and "データ" in body and _label(rows, _YES, point):
        _require(not CHARGE.search(body), "invalid_target")
        return True
    return False


_GOAL = (
    "Reach the transferred character's home lobby. Wait during loading. "
    "You may collect free login rewards and navigate without changing account or spending anything. "
    "Finish when the unobstructed lobby is visible."
)
_PUBLIC = {
    "home": ("The unobstructed character home lobby is visible.", None),
    "tap": ("A free action advances login without downloading, accepting terms or spending.",
            "the enabled foreground control that advances login"),
    "download": ("A free game-data download confirmation, not an app update.",
                 "the confirmation for the free game data"),
}


def _title(frame, allowed, log):
    """The public transfer link is the only pre-transfer model target."""
    safe = model_image(frame.image)
    safe[-24:] = 0
    if log is not None:
        log.unknown("transfer", image=None)
    try:
        result = choose("transfer", safe, allowed)
    except JevError as exc:
        if log is not None:
            log.decision(model=vision_agent.MODEL, action="stop", outcome="failed", reason=exc.reason,
                         elapsed_ms=0, called=getattr(exc, "called", True))
        raise Unrecognized(_BLOCKED) from None
    if log is not None:
        outcome = {"stop": "stopped", "wait": "waiting"}.get(result.choice, "proposed")
        log.decision(model=vision_agent.MODEL, action=result.choice, outcome=outcome,
                     reason="risk" if result.choice == "stop" else "", called=True,
                     confidence=result.confidence, elapsed_ms=result.elapsed_ms)
    return result, "model"


def decide(visit, frame, *, before_transfer=False, deadline=float("inf")):
    """The isolated transfer form and ordinary post-transfer navigation have different owners."""
    log = getattr(visit.runner, "screen_log", None)
    stage = "transfer" if before_transfer else "login"
    visit.rental.update()
    try:
        allowed, rows = _inspect(visit, frame, before_transfer)
        if allowed is None:
            visit.menu_session.discard_frames()
            if log is not None:
                log.known()
            return Proposal("wait")
        if before_transfer:
            result, source = _title(frame, allowed, log)
        else:
            session = visit.menu_session
            source = "jev"
            permission = ("One free game-data download is authorized." if "download" in allowed
                          else "Do not initiate another download.")
            result = session.read(
                frame.image, phase=stage, goal=f"{_GOAL} {permission}", options={k: _PUBLIC[k] for k in allowed},
                seq=frame.seq, at=frame.captured, rows=rows, reader=read_menu, deadline=deadline,
                memory=getattr(visit.runner, "memory", None), screen_log=log)
            if result.choice == "unknown":
                visit.check()
                result = session.review()
                source = session.review_source
        visit.check()
        _require(monotonic() < deadline, "timeout")
        if result.choice == "wait":
            return Proposal("wait")
        if result.choice == "stop":
            raise Unrecognized(_BLOCKED)
        if before_transfer:
            _require(result.choice == "transfer", "invalid")
            point = menu_point(result)
            _require(_label(rows, TITLE, point), "invalid_target")
        elif result.choice == "home":
            return Proposal("home", frame, source=source)

        fresh = visit.capture()
        _require(fresh.seq == frame.seq + 1)
        current, targets = _inspect(visit, fresh, before_transfer)
        _require(current == allowed, "menu_changed")
        if before_transfer:
            _require(monotonic() - frame.captured <= 12, "stale")
            _require(_still(frame.image, fresh.image, result.box), "menu_changed")
            _require(_label(targets, TITLE, point), "invalid_target")
            return Proposal("transfer", fresh, point, source)

        gesture = session.ground(result, fresh.image, seq=fresh.seq, at=fresh.captured, rows=targets,
                                 allow_download="download" in current)
        if not gesture:
            return Proposal("wait")
        kind = gesture["op"]
        point = None
        if kind == "tap":
            point = gesture["x"], gesture["y"]
            download = _download(frame.image, rows, point)
            _require(download == _download(fresh.image, targets, point), "menu_changed")
            if download:
                _require("download" in current, "blocked")
                kind = "download"
            elif result.choice == "download":
                raise _Blocked("invalid_target")
        return Proposal(kind, fresh, point, source, gesture)
    except _Blocked as exc:
        # A slow capture or an OCR outage grants no input and cannot establish a risk.
        if not before_transfer and exc.reason == "invalid_target":
            # Re-locate from a fresh frame before any input when a proposed control misses.
            session.review_source = "model"
            if log is not None:
                log.unknown(stage, image=None)
                log.decision(model="local", action=result.choice, called=False, outcome="rejected", reason=exc.reason)
            return Proposal("wait")
        waiting = not before_transfer and (
            exc.reason in ("stale", "menu_changed")
            or visit.rental.lease.get("download_sent") is True and exc.reason in ("ocr_unavailable", "keyboard_unavailable")
        )
        if log is not None:
            if not waiting:
                log.unknown(stage, image=None)
            log.decision(model="local", action="wait" if waiting else "stop", called=False,
                         outcome="waiting" if waiting else "rejected", reason=exc.reason)
        if not waiting:
            raise
        visit.menu_session.discard_frames()
        return Proposal("wait")
