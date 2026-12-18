"""Passive branch of the same VMOS screen decision path for read-only or timed states."""
import re
from time import monotonic

from drapo.device import PACKAGE
from drapo.jev import JevError
from drapo.jev_engine import model_image
from drapo.registration import Unrecognized, clean, recognize
from drapo.vision_agent import MODEL
from .menus import normalize, protected_game
from .transfer_screen import rectangles
from .vmos_fallback import choose, _LOADING
from .vmos_observer import observe_menu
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
    text = "".join(clean(row["text"]) for row in rows)
    if _LOADING.search(text) or image.std() < 3:
        return "loading"
    safe = model_image(image)
    safe[-24:] = 0
    return safe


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
