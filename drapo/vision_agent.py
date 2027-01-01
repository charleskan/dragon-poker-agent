from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .jev import Decision, JevError

MODEL = "google/gemini-4-neon"
GESTURES = {"tap": ("x", "y"), "swipe": ("x1", "y1", "x2", "y2"), "back": ()}
SPLIT_RESULTS_GOAL = (
    "Inspect the current foreground independently. Stop unless it clearly shows an ordinary post-battle "
    "results screen with visible level progress after combat has ended, such as remaining XP to the next level. "
    "Require exactly two visible "
    "controls side by side in opposite screen halves: one uniquely labeled free 次へ and one retry button. "
    "Stop for any ambiguity, hand of cards, ongoing play, dialog, revival, purchase, departure, other control, "
    "login or risk to private data. Never infer victory or defeat. Never tap retry. Only if all checks pass, "
    "attest level_progress=true and tap the center of 次へ to return. Give tight target_box and retry_box "
    "around their respective buttons in [left,top,right,bottom] order."
)
REFILL_GOAL = (
    "Only inspect the visible dialog. Stop unless it clearly says stamina was ALREADY restored, "
    "with exactly one free dismissal and no other choice, purchase, use, recovery, revive, start "
    "or confirmation. Never act on the background. For a visible OK or close button, tap its center "
    "with its exact target label and intent=dismiss_only. ONLY if explicitly told to tap anywhere "
    "to dismiss, tap the center of the completed restoration sentence with target=message and "
    "intent=tap_anywhere. In both cases give state=refill_done, shared=false and a tight target_box "
    "around the button or sentence. Stop on ambiguity."
)
REFILL_HEADINGS = ("スタミナ回復", "スタミナ全回復", "スタミナ回復完了", "スタミナ全回復完了", "回復完了", "お知らせ")
REFILL_HEADER_GOAL = REFILL_GOAL + (
    " Require exactly one non-interactive red heading above a sentence explicitly confirming restoration. "
    "Never tap the heading. Only tap the free close button or, for explicit tap-anywhere instructions, "
    "the restored sentence. Otherwise stop. Give the exact heading and tight text boxes for both lines."
)


def completion_tool(phase):
    return "victory" if phase == "results" else "finish"


@dataclass(frozen=True)
class RecoveryDecision(Decision):
    points: tuple[int, ...] = ()
    ms: int = 0
    event: dict | None = None
    shared: bool = False
    target_box: tuple = ()
    target: str = ""
    state: str = ""
    intent: str = ""
    events: tuple[dict, ...] = ()
    win_box: tuple = ()
    gain_box: tuple = ()
    heading: str = ""
    heading_box: tuple = ()
    restored_box: tuple = ()
    retry_box: tuple = ()
    level_progress: bool = False

    def gesture(self):
        if self.choice == "back":
            return dict(op="back")
        x, y, *end = self.points
        action = dict(op=self.choice, x=min(539, round(x * .54)), y=min(1199, round(y * 1.2)))
        if end:
            action.update(x2=min(539, round(end[0] * .54)), y2=min(1199, round(end[1] * 1.2)),
                          ms=375)
        return action


class VisionError(JevError):
    def __init__(self, reason, *, called, diagnostics=None, usage=(0, None)):
        super().__init__("Vision fallback unavailable")
        self.reason = reason
        self.called = called
        self.diagnostics = diagnostics or {}
        self.input_tokens, self.cost = usage


@runtime_checkable
class VisionAgent(Protocol):
    model: str

    def configured(self) -> bool:
        ...

    def decide(self, image, actions, *, phase: str = "unknown") -> Decision:
        ...

    def recover(self, history, *, goal, last_action, hint, phase, timeout) -> RecoveryDecision:
        ...

    def classify(self, crops, pages: dict[str, str]) -> str:
        ...


def get_agent() -> VisionAgent:
    from .openrouter_agent import OpenRouterAgent
    return OpenRouterAgent()


def configured() -> bool:
    return get_agent().configured()


def decide(image, actions, *, phase="unknown") -> Decision:
    return get_agent().decide(image, actions, phase=phase)


def recover(history, **context) -> RecoveryDecision:
    return get_agent().recover(history, **context)


def check():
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
    import cv2 as cv
    import numpy as np

    crop = np.zeros((65, 300, 3), dtype=np.uint8)
    cv.putText(crop, "Loading...", (48, 43), cv.FONT_HERSHEY_SIMPLEX, 1., (255, 255, 255), 2, cv.LINE_AA)
    agent = get_agent()
    result = agent.classify([crop], {"home": "Character home with menu", "unknown": "Other or loading"})
    if result != "unknown":
        raise VisionError("invalid", called=True)
    print("Menu agent check OK", agent.model, result, flush=True)
