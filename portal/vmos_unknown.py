"""Passive observation and agent tools for owned VMOS menus."""
import re
from time import monotonic

from drapo import vision_agent
from drapo.device import Frame, PACKAGE
from drapo.discovery import ENTRANCE
from drapo.jev import Box, Decision, JevError
from drapo.jev_engine import model_image
from drapo.jev_screen import _gesture, _still
from drapo.registration import Unrecognized, clean, recognize
from drapo.vision_agent import MENU_PAGES, MODEL, RecoveryDecision
from .jev_menu import record_decision
from .menu_session import WAIT, navigation_enabled
from .menus import normalize, protected_game
from .transfer_screen import rectangles
from .vmos_fallback import choose, _CLOSE
from .vmos_observer import _masked, observe_menu
from .vmos_panels import seen


def game_visible(phone):
    """Check foreground and keyboard without requesting another screenshot."""
    phone.check_game()
    return keyboard_hidden(phone)


def keyboard_hidden(phone):
    shown = re.findall(rb"\bmInputShown=(\S+)", phone.cmd("shell", "dumpsys", "input_method"))
    return bool(shown) and all(value == b"false" for value in shown)


def _public(image, identity):
    image = normalize(image)
    return _public_content(image) if identity.owns(image) else None


def _public_content(image):
    """Check a normalized frame only after the caller has established ownership."""
    if rectangles(image) or seen(image, "title") or seen(image, "download"):
        return None
    # Inspect only on device. No label text is a prompt, trace or screenshot caption.
    rows = recognize(image)
    if protected_game(rows):
        return None
    if image.std() < 3:
        return "loading"
    safe = model_image(image)
    safe[-24:] = 0
    return safe


_MENUS = {"menu", "home", "sync", "events", "event_list", "category", "collab", "difficulty", "return_home"}
_EVENTS = {"events", "event_list", "category", "collab", "difficulty"}
_STOP = RecoveryDecision("stop", 0, 0, None)
_UNKNOWN = RecoveryDecision("unknown", 0, 0, None)
_VIEW = Frame(None, PACKAGE, 540, 1200)
_LABELS = {
    "notice": _CLOSE,
    "home": re.compile(r"ホーム|home", re.I),
    "back": re.compile(r"戻る|もどる|back", re.I),
    "category": re.compile(r"(?:期間限定|スペシャル|特別|コラボ|イベント|スペダン)(?:イベント|ダンジョン|一覧|へ)?"),
    "entrance": ENTRANCE,
}
_LIST = re.compile(r"エリア|ダンジョン|STP最大|解放条件|[0-9]+/[0-9]+.{3,}まで")


def _actions(phase, options):
    if phase == "login":
        return options.keys() & {"notice", "download"}
    if phase not in _MENUS or options.keys() & {"depart", "confirm", "results", "teammates"}:
        return set()
    if phase in ("home", "return_home"):
        # Waiting for Special or an acknowledged Home tap permits only a notice.
        return {"notice"}
    actions = {"notice", "back", "home"}
    if not navigation_enabled():
        return actions
    # Normal quests can recognize a stale event page to return home, never to enter the event.
    if phase in _EVENTS or {"special", "event_list"} <= options.keys():
        actions.add("category")
        if phase in {"collab", "difficulty"} or options.keys() & {"difficulty", "entrance"}:
            actions.add("entrance")
    if phase in {"event_list", "difficulty"} or options.keys() & {"area", "scroll"}:
        actions.add("scroll")
    return actions


def _check_proposal(result, actions):
    if result.choice == "stop":
        return "stopped", "risk"
    if result.choice in ("wait", "resume") and result.box is None:
        return "waiting", "not_ready" if result.choice == "wait" else ""
    if result.choice == "unknown":
        return "rejected", "unknown"
    if (result.choice not in actions or not isinstance(result, RecoveryDecision)
            or not result.box):
        return "rejected", "invalid"
    try:
        _gesture(_VIEW, result.box, "scroll" if result.choice == "scroll" else "tap")
    except Unrecognized:
        return "rejected", "invalid_target"
    return "proposed", ""


def recover(history, *, goal, options, last_action, hint, phase, screen_log, timeout):
    """Call Gemini once. Caller owns role checks, capture, cancellation and input."""
    frames = tuple(history)[-5:]
    actions = _actions(phase, options)
    if not actions or not frames or not all(_masked(f.image) for f in frames):
        if screen_log is not None:
            screen_log.decision(model="local", action="stop", outcome="rejected", reason="protected", called=False)
        return _STOP
    began = monotonic()
    try:
        result = vision_agent.recover(frames, actions, goal=goal, options=options, last_action=last_action,
                                      hint=hint, phase=phase, timeout=timeout)
        if not isinstance(result, Decision):
            raise vision_agent.VisionError("invalid", called=True)
        called = True
        outcome, reason = _check_proposal(result, actions)
        if outcome == "proposed" and monotonic() - began >= timeout:
            outcome, reason = "rejected", "late"
    except vision_agent.VisionError as exc:
        result, called, outcome = _UNKNOWN, exc.called, "failed"
        reason = "model_timeout" if exc.reason == "timeout" else exc.reason
    record_decision(screen_log, MODEL, result, outcome, reason, monotonic() - began, called, frames)
    if phase == "login" and "download" not in actions and reason in ("model_timeout", "unavailable"):
        return WAIT
    if outcome == "failed" and reason in ("invalid", "tool_count", "tool_args"):
        return RecoveryDecision("rescan", 0, 0, None)
    return _UNKNOWN if outcome == "rejected" else result


def _matching_rows(rows, action):
    """Locate the requested control. The model interprets the dialog around it."""
    if protected_game(rows):
        return []
    match = _LIST.search if action == "scroll" else _LABELS[action].fullmatch
    candidates = [row for row in rows if row["confidence"] >= .65 and match(clean(row["text"]))]
    # An overlapping label makes the proposed target ambiguous, regardless of its wording.
    for row in candidates:
        x, y = row["x"] + row["w"] / 2, row["y"] + row["h"] / 2
        if any(other is not row and other["x"] <= x < other["x"] + other["w"]
               and other["y"] <= y < other["y"] + other["h"] for other in rows):
            return []
    return candidates


def has_category(rows):
    return len(_matching_rows(rows, "category")) == 1


def _targets(image, action):
    if rectangles(image) or any(seen(image, page) for page in ("title", "download", "depart", "depart_414")):
        return []
    if action == "category" and seen(image, "home"):
        return []
    return _matching_rows(recognize(image), action)


def learned_recovery(history, action, expected, *, phase="menu", options=None, rows=None):
    """Reuse a verified transition, never its coordinates. Other actions need a new proposal."""
    if not history or action not in _actions(phase, options or {}):
        return None
    if phase == "login":
        from .vmos_fallback import login_target
        box = login_target(action, history[-1].image, rows)
        return RecoveryDecision(action, None, None, box, expected=expected) if box else None
    if expected not in MENU_PAGES or action not in _LABELS:
        return None
    try:
        rows = _targets(history[-1].image, action)
    except Unrecognized:
        return None
    if len(rows) != 1:
        return None
    row, = rows
    x, y, w, h = (row[k] for k in ("x", "y", "w", "h"))
    box = Box(x/540, y/1200, (x+w)/540, (y+h)/1200, row["confidence"])
    return RecoveryDecision(action, row["confidence"], 1, box, expected=expected)


def _anchor(action, image, box, gesture):
    rows = _targets(image, action)
    if action == "scroll":
        # The swipe must stay inside a stable list, away from the header and footer.
        if box.top < .08 or box.bottom > .90:
            return None
        inside = [r for r in rows if box.left*540 <= r["x"]+r["w"]/2 <= box.right*540
                  and box.top*1200 <= r["y"] <= box.bottom*1200]
        if len(inside) >= 2 and max(r["y"] for r in inside)-min(r["y"] for r in inside) >= 60:
            return tuple(r["text"] for r in inside)
    else:
        labels = [row["text"] for row in rows if row["x"] <= gesture["x"] < row["x"] + row["w"]
                  and row["y"] <= gesture["y"] < row["y"] + row["h"]]
        if len(labels) == 1:
            return labels[0]


def ground_recovery(decision, original, current):
    """A new screenshot must independently support exactly the same proposed control."""
    action, box = decision.choice, decision.box
    if action not in (*_LABELS, "scroll") or not (_masked(original) and _masked(current)):
        return False
    try:
        gesture = _gesture(_VIEW, box, "scroll" if action == "scroll" else "tap")
        if not _still(original, current, box):
            return False
        before = _anchor(action, original, box, gesture)
        return before is not None and before == _anchor(action, current, box, gesture)
    except Unrecognized:
        return False


def consult(phone, frame, identity, screen_log, phase="menu", *, previous=None, elapsed_ms=0, last_action=None,
            after_jev=False):
    """Classify a short observation window. A wait can only request fresh local frames."""
    if screen_log is None:
        return "unknown" if after_jev else "stop"
    safe = prior = None
    try:
        if (frame.package == PACKAGE and identity and phase not in ("login", "transfer", "download")
                and game_visible(phone)):
            safe = _public(frame.image, identity)
            if safe is not None and previous is not None:
                prior = _public(previous, identity)
                if prior is None:
                    safe = None
            phone.check_game()
    except Unrecognized:
        # A local OCR failure is not evidence of an account conflict.
        screen_log.unknown(phase)
        screen_log.decision(model="local", action="unknown", outcome="failed", reason="unavailable", called=False)
        return "unknown"
    except Exception:
        safe = None
    if isinstance(safe, str):
        screen_log.known()
        return "wait"
    # Retain the checked gameplay frame for the administrator. Only the masked
    # copies above may reach the external observer or model.
    screen_log.unknown(phase, image=frame.image if safe is not None else None)
    if safe is None:
        screen_log.decision(model="local", action="stop", outcome="rejected", reason="protected", called=False)
        return "stop"
    if previous is not None:
        choice = observe_menu(None if isinstance(prior, str) else prior, safe,
                              elapsed_ms=elapsed_ms, last_action=last_action, screen_log=screen_log)
        if choice in ("stable", "wait"):
            return "wait"
        if choice != "unknown":
            return "stop"
    began = monotonic()
    try:
        decision = choose(phase, safe, set())
    except JevError as exc:
        screen_log.decision(model=MODEL, action="stop", outcome="failed", reason=getattr(exc, "reason", "invalid"),
                            called=getattr(exc, "called", True), elapsed_ms=round(1000*(monotonic()-began)))
        return "unknown" if previous is not None or after_jev else "stop"
    wait = decision.choice == "wait" and decision.box is None
    screen_log.decision(model=MODEL, action="wait" if wait else "stop", outcome="waiting" if wait else "stopped",
                        reason="" if wait else "risk", confidence=decision.confidence, elapsed_ms=decision.elapsed_ms)
    return "wait" if wait else "stop"
