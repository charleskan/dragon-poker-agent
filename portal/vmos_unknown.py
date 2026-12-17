"""Passive branch of the same VMOS screen decision path for read-only or timed states."""
import re
from time import monotonic

from drapo.device import PACKAGE
from drapo.jev import JevError
from drapo.jev_engine import model_image
from drapo.registration import clean, recognize
from drapo.vision_agent import MODEL
from .menus import normalize, UNSAFE
from .transfer_screen import rectangles, CONTEXT, DENIED, UNSAFE as ACCOUNT
from .vmos_fallback import choose, _RISK, _LOADING


def _public(phone, frame, identity):
    if frame.package != PACKAGE or not identity:
        return None
    image = normalize(frame.image)
    if not identity.owns(image) or rectangles(image):
        return None
    phone.check_game()
    shown = re.findall(rb"\bmInputShown=(\S+)", phone.cmd("shell", "dumpsys", "input_method"))
    if not shown or any(value != b"false" for value in shown):
        return None
    # Inspect only on device. No label text is a prompt, trace or screenshot caption.
    text = "".join(clean(row["text"]) for row in recognize(image))
    if any(pattern.search(text) for pattern in (UNSAFE, ACCOUNT, CONTEXT, DENIED, _RISK)):
        return None
    phone.check_game()
    if _LOADING.search(text) or image.std() < 3:
        return "loading"
    safe = model_image(image)
    safe[-24:] = 0
    return safe


def consult(phone, frame, identity, screen_log, phase="menu"):
    """The caller supplies a stable unknown, discards it afterwards and re-observes on wait."""
    if screen_log is None:
        return "stop"
    try:
        safe = _public(phone, frame, identity)
    except Exception:
        safe = None
    if isinstance(safe, str):
        screen_log.known()
        return "wait"
    screen_log.unknown(phase, image=safe)
    if safe is None:
        screen_log.decision(model="local", action="stop", outcome="rejected", reason="protected", called=False)
        return "stop"
    began = monotonic()
    try:
        decision = choose(phase, safe, set())
    except JevError as exc:
        screen_log.decision(model=MODEL, action="stop", outcome="failed", reason=getattr(exc, "reason", "invalid"),
                            called=getattr(exc, "called", True), elapsed_ms=round(1000*(monotonic()-began)))
        return "stop"
    wait = decision.choice == "wait" and decision.box is None
    screen_log.decision(model=MODEL, action="wait" if wait else "stop", outcome="waiting" if wait else "stopped",
                        reason="" if wait else "risk", confidence=decision.confidence, elapsed_ms=decision.elapsed_ms)
    return "wait" if wait else "stop"
