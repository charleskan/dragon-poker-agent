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
from .menu_session import MENU_MAX_AGE
from .menus import CHARGE, UNSAFE, protected_game
from .transfer_screen import CONTEXT, DENIED, TITLE, UNSAFE as ACCOUNT, rectangles
from .vmos_panels import BUTTONS, download_point, seen


@dataclass(frozen=True)
class Proposal:
    kind: str
    frame: object = None
    point: tuple | None = None
    source: str = "model"


_BLOCKED = "未能安全核對遊戲畫面，已停止操作。"


class _Rejected(JevError):
    def __init__(self, reason, *, called=True):
        self.reason, self.called = reason, called
        super().__init__(_BLOCKED)


def choose(phase, image, actions) -> Decision:
    """Use the secondary model only. Never pass the primary client's credentials."""
    if not isinstance(actions, (set, frozenset, list, tuple)) or not set(actions) <= _TARGETS.keys():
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


_CLOSE = re.compile(r"閉じる|とじる|close|×|x", re.I)
_YES = re.compile(r"OK|ダウンロード(?:する)?", re.I)
_START = re.compile(r"(?:touch|tap)(?:to|the)?(?:start|screen)|タッチしてスタート|ゲームスタート", re.I)
_TARGETS = {"transfer": TITLE, "notice": _CLOSE, "download": _YES}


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
        downloaded = lease.get("download_sent") is True
        _require(visit.runner.vmos_download is True or downloaded, "blocked")
        actions = {"notice"} if downloaded else {"notice", "download"}
        panels = {name for name in _PUBLIC if seen(im, name)}
        if panels:
            _require(len(panels) == 1 and panels <= actions, "mismatch")
            actions = panels
    visit.phone.check_game()
    shown = re.findall(rb"\bmInputShown=(\S+)", visit.phone.cmd("shell", "dumpsys", "input_method"))
    _require(shown, "keyboard_unavailable")
    _require(all(v == b"false" for v in shown), "keyboard")
    visit.check()
    _require(0 <= monotonic() - frame.captured <= 8, "stale")
    return actions, rows


def login_target(action, image, rows):
    """Locate a previously verified prompt on this screen. Never reuse a stored position."""
    if action == "download" and (point := download_point(image)):
        x, y = point
        return Box((x-20)/540, (y-12)/1200, (x+20)/540, (y+12)/1200, None)
    candidates = [row for row in rows if _TARGETS[action].fullmatch(clean(row["text"])) and row["confidence"] >= .65]
    if len(candidates) != 1:
        return None
    row, = candidates
    x, y, w, h = (row[k] for k in ("x", "y", "w", "h"))
    if not (17 <= w <= 300 and 13 <= h <= 80):
        return None
    return Box(x/540, y/1200, (x+w)/540, (y+h)/1200, row["confidence"])


def _ground(action, point, rows, image):
    """Require a reviewed panel or a unique matching label on both frames."""
    if action == "download":
        known = download_point(image)
    elif action == "notice":
        known = next((target for name, target in BUTTONS.items()
                      if name not in ("title", "download") and seen(image, name)), None)
    else:
        known = None
    if known:
        _require(all(abs(a-b) <= 12 for a, b in zip(known, point)), "invalid_target")
        return
    if action == "download":
        body = "".join(clean(r["text"]) for r in rows)
        _require("ダウンロード" in body and "データ" in body and not CHARGE.search(body), "invalid_target")
    matches = [r for r in rows if r["confidence"] >= .65 and _TARGETS[action].fullmatch(clean(r["text"]))
               and 0 < r["w"] <= 300 and 0 < r["h"] <= 80
               and r["x"] <= point[0] < r["x"] + r["w"] and r["y"] <= point[1] < r["y"] + r["h"]]
    _require(len(matches) == 1, "invalid_target")


_GOAL = (
    "Reach the lobby after account transfer. Wait through loading. "
    "Judge the effect of the visible control. Use only the listed actions."
)
_PUBLIC = {
    "notice": ("An informational overlay that can be dismissed without committing to anything.",
               "the visible close or continue control that only dismisses this overlay"),
    "download": ("A free game-data download confirmation with a distinct Cancel option, not an app update.",
                 "the OK or ダウンロード button on that game-data dialog"),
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
    """A wait needs no button evidence. A tap always needs two independent local checks."""
    log = getattr(visit.runner, "screen_log", None)
    stage = "transfer" if before_transfer else "login"
    visit.rental.update()
    try:
        allowed, rows = _inspect(visit, frame, before_transfer)
        if allowed is None:
            visit.menu_session.reset()
            if log is not None:
                log.known()
            return Proposal("wait")
        if before_transfer:
            result, source = _title(frame, allowed, log)
        else:
            session = visit.menu_session
            source = "jev"
            result = session.read(
                frame.image, phase=stage, goal=_GOAL, options={k: _PUBLIC[k] for k in allowed},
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
        _require(result.choice in allowed, "invalid")
        point = menu_point(result)
        _ground(result.choice, point, rows, frame.image)
        fresh = visit.capture()
        _require(fresh.seq == frame.seq + 1)
        _require(_still(frame.image, fresh.image, result.box), "menu_changed")
        current, targets = _inspect(visit, fresh, before_transfer)
        max_age = 12 if before_transfer else MENU_MAX_AGE
        _require(current == allowed and monotonic() - frame.captured <= max_age, "stale")
        _ground(result.choice, point, targets, fresh.image)
        return Proposal(result.choice, fresh, point, source)
    except _Blocked as exc:
        # A slow capture or an OCR outage grants no input and cannot establish a risk.
        if not before_transfer and exc.reason == "invalid_target" and source in ("jev", "local"):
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
        visit.menu_session.reset()
        return Proposal("wait")
