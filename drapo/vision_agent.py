"""Worker vision-agent interface. Providers cannot receive a phone or execute an action."""
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .jev import Decision, JevError

MODEL = "google/gemini-4-neon"
MENU_PAGES = ("menu", "home", "category", "event_list", "collab", "difficulty", "cards", "deck", "sp",
              "everyone", "areas", "stage")


@dataclass(frozen=True)
class RecoveryDecision(Decision):
    """A menu proposal still requires local grounding and a verified destination."""
    expected: str = ""


class VisionError(JevError):
    """Safe failure category and whether the model request left the worker."""
    def __init__(self, reason, *, called):
        super().__init__("Vision fallback unavailable")
        self.reason = reason
        self.called = called


@runtime_checkable
class VisionAgent(Protocol):
    model: str

    def configured(self) -> bool:
        """Local preflight only."""
        ...

    def decide(self, image, actions, *, phase: str = "unknown") -> Decision:
        """Return one proposal from a masked screen. Empty actions permit only wait or stop."""
        ...

    def decide_login(self, history, actions, *, timeout) -> Decision:
        """Inspect public post-transfer screens for loading, notices or a game-data download."""
        ...

    def recover(self, history, actions, *, goal, options, last_action, hint, phase, timeout) -> RecoveryDecision:
        """Propose one reversible menu action using an ordered history of masked frames."""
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


def decide_login(history, actions, *, timeout) -> Decision:
    return get_agent().decide_login(history, actions, timeout=timeout)


def recover(history, actions, **context) -> RecoveryDecision:
    return get_agent().recover(history, actions, **context)


def check():
    """Worker smoke test with a fixed synthetic frame and no permitted gesture."""
    import cv2 as cv
    import numpy as np

    frame = np.zeros((1200, 540, 3), dtype=np.uint8)
    cv.putText(frame, "Loading...", (155, 600), cv.FONT_HERSHEY_SIMPLEX, 1.4,
               (255, 255, 255), 3, cv.LINE_AA)
    result = decide(frame, set())
    if result.choice not in ("wait", "stop") or result.box is not None or result.valid != 0:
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
