"""Passive observation and agent tools for owned VMOS menus."""
import re
from time import monotonic

from drapo import vision_agent
from drapo.device import PACKAGE
from drapo.jev import Decision, JevError
from drapo.jev_engine import model_image
from drapo.registration import Unrecognized, recognize
from drapo.vision_agent import GESTURES, MODEL, RecoveryDecision
from .jev_menu import record_decision
from .menu_session import NavigationIncomplete, WAIT
from .menus import normalize, protected_game
from .transfer_screen import rectangles
from .vmos_fallback import choose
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


def recover(history, *, goal, last_action, hint, phase, screen_log, timeout, memory_miss=None):
    """One turn of the device agent. Only MenuSession may start or resume control."""
    frames = tuple(history)
    if not frames or not all(_masked(f.image) for f in frames):
        if screen_log is not None:
            screen_log.decision(model="local", action="stop", outcome="rejected", reason="protected", called=False)
        return RecoveryDecision("stop", 0, 0, None)
    began = monotonic()
    diagnostics = None
    try:
        result = vision_agent.recover(frames, goal=goal, last_action=last_action, hint=hint,
                                      phase=phase, timeout=timeout)
        called = True
        if not isinstance(result, Decision):
            raise vision_agent.VisionError("invalid", called=True)
        if result.choice == "stop":
            outcome, reason = "stopped", "no_action"
        elif result.choice == vision_agent.completion_tool(phase):
            outcome, reason = "proposed", ""
        elif result.choice in ("screenshot", "wait"):
            outcome, reason = "waiting", "not_ready" if result.choice == "wait" else ""
        elif phase == "events" and result.choice == "record_event":
            outcome, reason = "proposed", ""
        elif result.choice not in GESTURES or not isinstance(result, RecoveryDecision):
            outcome, reason = "rejected", "invalid"
        elif monotonic() - began >= timeout:
            outcome, reason = "rejected", "late"
        else:
            outcome, reason = "proposed", ""
    except vision_agent.VisionError as exc:
        result = RecoveryDecision("unknown", 0, 0, None)
        called, outcome = exc.called, "failed"
        diagnostics = exc.diagnostics
        reason = "model_timeout" if exc.reason == "timeout" else exc.reason
    if phase in ("event_run", "results") and isinstance(result, RecoveryDecision) and result.choice == "tap":
        diagnostics = dict(diagnostics or {}, target_box_supplied=bool(result.target_box))
        if phase == "results":
            diagnostics["win_box_supplied"] = bool(result.win_box)
    if memory_miss:
        diagnostics = dict(diagnostics or {}, memory_miss=memory_miss)
    record_decision(screen_log, MODEL, result, outcome, reason, monotonic() - began, called, frames,
                    phase=phase, diagnostics=diagnostics)
    if phase == "login" and (reason == "blocked" or reason == "unavailable" and not called):
        raise NavigationIncomplete("登入服務目前無法處理請求，請聯絡管理員。")
    if phase in ("login", "events") and called and reason in ("model_timeout", "unavailable", "late"):
        return WAIT
    if reason in ("invalid", "tool_count", "tool_args", "tool_forbidden"):
        return RecoveryDecision("rescan", 0, 0, None)
    return RecoveryDecision("unknown", 0, 0, None) if outcome == "rejected" else result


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
        record_decision(screen_log, MODEL, Decision("stop", 0, 0, None), "failed", getattr(exc, "reason", "invalid"),
                        monotonic() - began, getattr(exc, "called", True), (), phase=phase,
                        diagnostics=getattr(exc, "diagnostics", None))
        return "unknown" if previous is not None or after_jev else "stop"
    wait = decision.choice == "wait" and decision.box is None
    record_decision(screen_log, MODEL, decision, "waiting" if wait else "stopped", "" if wait else "risk",
                    monotonic() - began, True, (), phase=phase)
    return "wait" if wait else "stop"
