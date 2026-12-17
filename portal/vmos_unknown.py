"""Passive branch of the same VMOS screen decision path for read-only or timed states."""
import re
from time import monotonic

from drapo.device import PACKAGE
from drapo.jev import JevError
from drapo.jev_engine import model_image
from drapo.registration import Unrecognized, clean, recognize
from drapo.vision_agent import MODEL
from .menus import normalize, UNSAFE
from .transfer_screen import rectangles, CONTEXT, DENIED, UNSAFE as ACCOUNT
from .vmos_fallback import choose, _RISK, _LOADING
from .vmos_observer import observe_menu


def _public(image, identity):
    image = normalize(image)
    return _public_content(image) if identity.owns(image) else None


def _public_content(image):
    """Check a normalized frame only after the caller has established ownership."""
    if rectangles(image):
        return None
    # Inspect only on device. No label text is a prompt, trace or screenshot caption.
    text = "".join(clean(row["text"]) for row in recognize(image))
    if any(pattern.search(text) for pattern in (UNSAFE, ACCOUNT, CONTEXT, DENIED, _RISK)):
        return None
    if _LOADING.search(text) or image.std() < 3:
        return "loading"
    safe = model_image(image)
    safe[-24:] = 0
    return safe


def consult(phone, frame, identity, screen_log, phase="menu", *, previous=None, elapsed_ms=0, last_action=None):
    """Classify a short observation window. A wait can only request fresh local frames."""
    if screen_log is None:
        return "stop"
    safe = prior = None
    try:
        if frame.package == PACKAGE and identity:
            phone.check_game()
            shown = re.findall(rb"\bmInputShown=(\S+)", phone.cmd("shell", "dumpsys", "input_method"))
            if shown and all(value == b"false" for value in shown):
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
    screen_log.unknown(phase, image=safe)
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
        return "unknown" if previous is not None else "stop"
    wait = decision.choice == "wait" and decision.box is None
    screen_log.decision(model=MODEL, action="wait" if wait else "stop", outcome="waiting" if wait else "stopped",
                        reason="" if wait else "risk", confidence=decision.confidence, elapsed_ms=decision.elapsed_ms)
    return "wait" if wait else "stop"
