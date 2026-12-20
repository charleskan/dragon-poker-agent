"""Worker vision-agent interface. Providers cannot receive a phone or execute an action."""
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .jev import Decision, JevError

MODEL = "google/gemini-4-neon"
GESTURES = {"tap": ("x", "y"), "swipe": ("x1", "y1", "x2", "y2"), "back": ()}


def completion_tool(phase):
    return "victory" if phase == "results" else "finish"


@dataclass(frozen=True)
class RecoveryDecision(Decision):
    """One navigation choice with optional catalogue reports. Coordinates are normalized to the whole frame."""
    points: tuple[int, ...] = ()
    ms: int = 0
    event: dict | None = None
    shared: bool = False
    target_box: tuple = ()
    target: str = ""
    state: str = ""
    intent: str = ""
    events: tuple[dict, ...] = ()  # Multi-call replies only. Single reports use event.
    win_box: tuple = ()

    def gesture(self):
        """Translate tool arguments to the same viewport as a Jev gesture."""
        if self.choice == "back":
            return dict(op="back")
        x, y, *end = self.points
        action = dict(op=self.choice, x=min(539, round(x * .54)), y=min(1199, round(y * 1.2)))
        if end:
            action.update(x2=min(539, round(end[0] * .54)), y2=min(1199, round(end[1] * 1.2)),
                          ms=375)
        return action


class VisionError(JevError):
    """Safe failure category and whether the model request left the worker."""
    def __init__(self, reason, *, called, diagnostics=None):
        super().__init__("Vision fallback unavailable")
        self.reason = reason
        self.called = called
        self.diagnostics = diagnostics or {}


@runtime_checkable
class VisionAgent(Protocol):
    model: str

    def configured(self) -> bool:
        """Local preflight only."""
        ...

    def decide(self, image, actions, *, phase: str = "unknown") -> Decision:
        """Return one proposal from a masked screen. Empty actions permit only wait or stop."""
        ...

    def recover(self, history, *, goal, last_action, hint, phase, timeout) -> RecoveryDecision:
        """Choose the next device tool while the agent owns navigation."""
        ...

    def classify(self, crops, pages: dict[str, str]) -> str:
        """Return a page label from the supplied vocabulary, never a gesture."""
        ...


def get_agent() -> VisionAgent:
    """The only provider selection point. Load the worker adapter on first use."""
    from .openrouter_agent import OpenRouterAgent
    return OpenRouterAgent()


def configured() -> bool:
    return get_agent().configured()


def decide(image, actions, *, phase="unknown") -> Decision:
    return get_agent().decide(image, actions, phase=phase)


def recover(history, **context) -> RecoveryDecision:
    return get_agent().recover(history, **context)


def check():
    """Worker smoke test with a fixed synthetic frame and no permitted gesture."""
    import cv2 as cv
    import numpy as np

    frame = np.zeros((1200, 540, 3), dtype=np.uint8)
    cv.putText(frame, "Loading...", (155, 600), cv.FONT_HERSHEY_SIMPLEX, 1.4,
               (255, 255, 255), 3, cv.LINE_AA)
    result = decide(frame, set())
    if result.choice not in ("wait", "stop") or result.box is not None:
        raise VisionError("invalid", called=True)
    print("Vision agent check OK", MODEL, result.choice, flush=True)


def check_menu():
    """No account, phone or UI action. Exercise the separate menu enum schema."""
    import cv2 as cv
    import numpy as np

    crop = np.zeros((65, 300, 3), dtype=np.uint8)
    cv.putText(crop, "Loading...", (48, 43), cv.FONT_HERSHEY_SIMPLEX, 1., (255, 255, 255), 2, cv.LINE_AA)
    agent = get_agent()
    result = agent.classify([crop], {"home": "Character home with menu", "unknown": "Other or loading"})
    if result != "unknown":
        raise VisionError("invalid", called=True)
    print("Menu agent check OK", agent.model, result, flush=True)
