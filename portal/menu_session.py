"""Goal-scoped menu control. Only the calling task can operate the phone."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from hashlib import sha256
import os
import time

import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.jev import Decision
from drapo.jev_engine import model_image
from drapo.jev_screen import _gesture, _still
from drapo.registration import Unrecognized, clean, recognize
from drapo.vision_agent import RecoveryDecision
from .jev_menu import frame_evidence, read_menu
from .menus import CHARGE, SESSION_CONFLICT, UnsafeMenu, protected_game
from .transfer_screen import rectangles
from .vmos_observer import same_menu
from .vmos_panels import seen

MENU_MAX_AGE = 20
STEP_LIMIT = 60
WAIT = Decision("wait", 1, 0, None)
_VIEW = Frame(None, PACKAGE, 540, 1200)


def navigation_enabled():
    return os.getenv("DRAPO_MENU_NAVIGATION") != "off"


class NavigationIncomplete(Unrecognized):
    """No outstanding input or possible spend, but the menu did not resolve."""


@dataclass(frozen=True)
class Observation:
    image: np.ndarray
    seq: int
    at: float
    first_at: float
    duplicates: int = 0


@dataclass(frozen=True)
class Step:
    """A named page is public. A screen matched by appearance belongs to the role."""
    source: str
    action: str
    vector: bytes | None = None
    expires_at: datetime | None = None
    landmark: str | None = None


def _landmarks(rows):
    """Relocate a previous tap from a unique visible label. Only its digest survives this job."""
    labels = {}
    for row in rows:
        label = clean(row["text"])
        if (not label or any(c.isdigit() for c in label) or row.get("y", 0) < 96
                or row["y"] + row["h"] > 1176):
            continue
        # Old records identified headings, not the actual control under the tap.
        key = "@" + sha256(b"tap\0" + label.encode()).hexdigest()[:23]
        labels[key] = None if key in labels else (row["x"], row["y"], row["w"], row["h"])
    return {key: box for key, box in labels.items() if box}


class FrameWindow(deque):
    """Distinct, already masked observations for one uninterrupted step."""

    def __init__(self):
        super().__init__(maxlen=1 if os.getenv("DRAPO_MENU_FRAMES") == "off" else 5)

    def observe(self, safe, seq, at):
        record = Observation(safe, seq, at, at)
        if self and same_menu(self[-1].image, safe):
            prior = self.pop()
            record = Observation(safe, seq, at, prior.first_at, prior.duplicates + 1)
        self.append(record)


def _masked(image, rows=None, *, allow_download=False):
    if rows is None:
        rows = recognize(image)
    if SESSION_CONFLICT.search("".join(r["text"] for r in rows)):
        raise UnsafeMenu("原機出現另一部裝置登入的提示，已停止。")
    if (rectangles(image) or seen(image, "title") or (not allow_download and seen(image, "download"))
            or protected_game(rows)):
        raise UnsafeMenu("遊戲畫面需要持有人核對，沒有傳送畫面。")
    safe = model_image(image)
    safe[-24:] = 0
    return safe


def _under(box, x, y):
    left, top, w, h = box
    return left <= x < left + w and top <= y < top + h


def device_action(action):
    """Scale a normalized menu gesture to the VMOS input size."""
    return {k: v * 2 if k in ("x", "y", "x2", "y2") else v for k, v in action.items()}


class MenuSession:
    """Separate the lifetime of the current goal from the age of any proposed input."""

    def __init__(self, clock=None):
        self.clock = clock or (lambda: time.monotonic())
        self.frames = FrameWindow()
        self.log = None
        self.progress()

    @property
    def duplicates(self):
        return self.frames[-1].duplicates if self.frames else 0

    def progress(self):
        self.frames.clear()
        self.until = None
        self.misses = 0
        self.review_source = None
        self.wait_until = None
        self.phase = None
        self.pending = None
        self.before = None
        self.completed = []
        self.last_input = None
        self.paused_until = None
        self.retry = False
        self.landmark = None
        self.landmarks = {}

    reset = progress

    def discard_frames(self):
        """A transient capture failure does not undo an acknowledged input."""
        self.frames.clear()
        self.wait_until = None
        self.misses = 0

    def _local(self, action, outcome, reason=""):
        if self.log is not None:
            self.log.decision(model="local", action=action, outcome=outcome, reason=reason,
                              called=False, **frame_evidence(tuple(self.frames)[-1:]))

    def _remaining(self):
        remaining = self.until - self.clock()
        if remaining <= 0:
            self._local("stop", "failed", "no_progress")
            raise NavigationIncomplete("選單沒有新進度，已結束今次操作。")
        return remaining

    def read(self, image, *, goal, options, seq, at, memory, phase="menu", last_action=None,
             screen_log=None, deadline=None, reader=read_menu, rows=None, event=None):
        """Called after foreground, ownership, keyboard and control-sequence checks."""
        from .visual_memory import menu_vector

        self.log = screen_log
        if phase == "login":
            self.until = deadline
        elif self.phase == "login":
            # The role strip has reappeared. Let the owning task identify the lobby.
            self.frames.clear()
            self.review_source = None
            self.misses = 0
            self.until = None
        if self.until is None:
            self.until = self.clock() + STEP_LIMIT
        self.deadline = deadline
        if deadline is not None:
            self.until = min(self.until, deadline)
        self._remaining()
        if at is None:
            at = self.clock()
        if seq is None:
            seq = self.frames[-1].seq + 1 if self.frames else 1
        if self.frames and (seq <= self.frames[-1].seq or at < self.frames[-1].at):
            self._local("rescan", "rejected", "duplicate")
            return WAIT
        try:
            if rows is None:
                rows = recognize(image)
            safe = _masked(image, rows, allow_download="download" in options)
        except Unrecognized as exc:
            reason = "protected" if isinstance(exc, UnsafeMenu) else "unavailable"
            self._local("stop", "rejected", reason)
            self.reset()
            raise
        if self.paused_until and self.clock() < self.paused_until:
            return WAIT
        self.paused_until = None
        self.vector = menu_vector(safe)
        if self.pending and self.before and same_menu(self.before.image, safe):
            self._local(self.pending.action, "rejected", "no_progress")
            if self.review_source != "model" and not self.frames:
                self.frames.observe(safe, seq, at)
                return WAIT
            # Acknowledgement alone is not a successful transition.
            self.pending = None
            self.review_source = "model"
        elif self.pending and self.completed and any(self.vector):
            # Returning to a previous screen erases the detour from the learned path.
            for i, step in enumerate(self.completed):
                if step.vector == self.vector:
                    del self.completed[i:]
                    self.pending = None
                    self.review_source = "model"
                    break
        if self.frames and self.wait_until and at < self.wait_until and same_menu(self.frames[-1].image, safe):
            return WAIT
        self.wait_until = None
        self.frames.observe(safe, seq, at)
        self.goal, self.phase = goal, phase
        self.last_action = self.pending.action if self.pending else last_action
        self.memory = memory
        self.key = phase if phase == "login" else f"{phase}:{goal}"
        self.expires_at = None
        if event:
            self.key += f":{event['title']}:{event['until']}"
            self.expires_at = datetime.fromisoformat(event["until"])
        self.landmark = None
        self.landmarks = _landmarks(rows)
        self.learned = None
        self.hint = ""
        if memory is not None:
            step = memory.recommend(self.key, self.vector, self.landmarks)
            hint = memory.hint(step, None if phase == "login" else self.last_action)
            self.hint = hint if isinstance(hint, str) else ""
            if self.hint:
                self._local("rescan", "proposed", "memory_hit")
            if (isinstance(step, tuple) and (step[0] == "tap" or step[0] == "download" and "download" in options)
                    and step[2] in self.landmarks
                    and self.review_source != "model" and os.getenv("DRAPO_MENU_RECOVERY") != "off"):
                self.landmark = step[2]
                x, y, w, h = self.landmarks[self.landmark]
                point = (round((x + w / 2) / .54), round((y + h / 2) / 1.2))
                self.learned = RecoveryDecision("tap", None, None, None, points=point)
                return Decision("unknown", 0, 0, None)
        if self.review_source == "model" or self.misses and self.duplicates:
            return self._handoff(image)
        decision = reader(image, goal=goal, options=options, last_action=self.last_action,
                          screen_log=screen_log, history=tuple(self.frames), hint=self.hint,
                          timeout=min(4., self._remaining()))
        self._remaining()
        choice = decision.choice
        if choice == "stop":
            # A primary model's abstention is not independent evidence of a purchase.
            if any(CHARGE.search(clean(r["text"])) for r in rows):
                raise UnsafeMenu("畫面涉及消耗，需要持有人核對。")
            return self._handoff(image)
        if choice == "wait":
            if self.duplicates and at - self.frames[-1].first_at >= MENU_MAX_AGE:
                return self._handoff(image)
            self.misses = 0
            if phase == "login" and "download" not in options:
                self.wait_until = at + MENU_MAX_AGE
            return WAIT
        if choice == "unknown":
            self.misses += 1
            if self.misses == 1:
                return WAIT
            return self._handoff(image)
        self.misses = 0
        return decision

    def _handoff(self, image):
        if self.log is not None and self.review_source != "model":
            self.log.unknown(self.phase, image=None if self.phase == "login" else image)
        return Decision("unknown", 0, 0, None)

    def sent(self, source, action):
        """The phone acknowledged navigation from a verified, named page."""
        self.progress()
        self.pending = Step(source, action)

    def observed(self, cue):
        """Only a destination verified by the calling task can confirm an input."""
        step, self.pending = self.pending, None
        if not step:
            return False
        if step.vector is None:
            if step.source == cue and step.action != "scroll":
                return False
            self.memory.record(step.source, step.action, cue)
            return True
        # Learn only paths that reached an independently observed destination.
        for prior in [*self.completed, step]:
            if self.memory is not None:
                self.memory.learn(prior.source, prior.vector, prior.action, cue,
                                  expires_at=prior.expires_at, landmark=prior.landmark)
            self._local(prior.action, "verified")
        self.completed.clear()
        self.before = None
        self.last_input = None
        self.review_source = None
        self.retry = False
        self.until = self.clock() + STEP_LIMIT
        if self.deadline is not None:
            self.until = min(self.until, self.deadline)
        if self.log is not None:
            self.log.known()
        return True

    def review(self):
        decision = self.accept(self.recovery()())
        if decision.choice == "stop":
            raise NavigationIncomplete("Agent 未找到可繼續的操作，未完成目前目標。")
        if decision.choice == "unknown":
            raise NavigationIncomplete("未能辨認目前遊戲選單，沒有操作。")
        return decision

    def accept(self, decision):
        """Apply the answer on the owning loop only, after discarding any cancelled request."""
        if decision.choice == "rescan":
            if self.retry:
                raise NavigationIncomplete("模型未能提供可執行的操作，沒有送出。")
            self.retry = True
            return WAIT
        self.retry = False
        self.misses = 0
        if decision.choice == "finish":
            self.review_source = None
            self.discard_frames()
            return WAIT
        if decision.choice in ("wait", "screenshot"):
            self.paused_until = min(self.until, self.clock() + getattr(decision, "ms", 0) / 1000)
            return WAIT
        return decision

    def recovery(self, deadline=None):
        """Freeze the request so a late reply cannot read a newer session's frames."""
        from .vmos_unknown import recover

        if deadline is not None:
            self.until = min(self.until, deadline)
        frames = tuple(self.frames)
        remaining = min(self._remaining(), frames[-1].at + MENU_MAX_AGE - self.clock()) - 1
        if remaining <= 0:
            self._local("rescan", "rejected", "stale")
            raise NavigationIncomplete("沒有足夠時間重新核對選單，沒有操作。")
        if os.getenv("DRAPO_MENU_RECOVERY") == "off":
            raise NavigationIncomplete("選單恢復已停用，沒有操作。")
        if self.learned:
            proposal = self.learned
            self.review_source = "local"
            self._local(proposal.choice, "proposed", "memory_hit")
            return lambda: proposal
        self.review_source = "model"
        # Retain the pre-action view for comparison, without reusing it for input.
        if self.before and len(frames) < self.frames.maxlen:
            frames = (self.before, *frames)
        goal = self.goal + (" The previous call was malformed. No input was sent." if self.retry else "")
        return partial(recover, frames, goal=goal, last_action=self.last_input or self.last_action,
                       hint=self.hint, phase=self.phase, screen_log=self.log, timeout=remaining)

    def ground(self, decision, image, *, seq, at, rows=None, allow_download=False):
        """Apply the requested point on the same foreground. Never move it to a named button."""
        self._remaining()
        prior = self.frames[-1]
        now = self.clock()
        if seq <= prior.seq or not prior.at <= at <= now or now - prior.at > MENU_MAX_AGE:
            self._local(decision.choice, "rejected", "stale")
            return None
        if rows is None:
            rows = recognize(image)
        safe = _masked(image, rows, allow_download=allow_download)
        if not _still(prior.image, safe, decision.box):
            self._local(decision.choice, "rejected", "menu_changed")
            return None
        self._remaining()
        if self.clock() - prior.at > MENU_MAX_AGE:
            self._local(decision.choice, "rejected", "stale")
            return None
        if isinstance(decision, RecoveryDecision):
            action = decision.gesture()
        else:
            action = _gesture(_VIEW, decision.box, "scroll" if decision.choice == "scroll" else "tap")
        if action["op"] == "tap":
            x, y = action["x"], action["y"]
            # A small changed control can be invisible in a whole-frame average.
            region = np.s_[max(0, y-12):y+12, max(0, x-18):x+18]
            if np.abs(prior.image[region].astype(float) - safe[region]).mean() >= 9:
                self._local(decision.choice, "rejected", "menu_changed")
                return None
            for row in rows:
                if CHARGE.search(clean(row["text"])) and ("x" not in row or _under(
                        (row["x"], row["y"], row["w"], row["h"]), x, y)):
                    raise UnsafeMenu("操作涉及消耗，需要持有人核對。")
            expected = self.landmark
            matches = [key for key, box in self.landmarks.items() if _under(box, x, y)]
            self.landmark = matches[0] if len(matches) == 1 else None
            if self.learned:
                current = _landmarks(rows).get(expected)
                if not current or not _under(current, x, y):
                    self.review_source = "model"
                    return None
        return action

    def acknowledge(self, decision):
        self._local(decision.choice, "acknowledged")
        self.expect(decision.choice, decision.gesture() if isinstance(decision, RecoveryDecision) else None)

    def expect(self, action, gesture=None):
        """Called only after the device accepted the input."""
        self.last_input = action
        if gesture:
            self.last_input = {k: round(v * 1000 / (540 if k.startswith("x") else 1200))
                               if k in ("x", "y", "x2", "y2") else v for k, v in gesture.items()}
        if self.pending and self.pending.vector is not None:
            self.completed.append(self.pending)
        self.before = self.frames[-1]
        self.pending = Step(self.key, action, self.vector, self.expires_at, self.landmark)
        self.discard_frames()
