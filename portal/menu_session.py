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
from .jev_menu import frame_evidence, read_menu
from .menus import UnsafeMenu, protected_game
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
    image: np.ndarray | None = None
    expires_at: datetime | None = None
    landmark: str | None = None


def _landmarks(rows):
    """Match an optional agent pointer to a unique local heading. Retain only its digest."""
    labels = {}
    for row in rows:
        label = clean(row["text"])
        if (len(label) < 3 or any(c.isdigit() for c in label) or row.get("y", 0) < 96
                or row["y"] + row["h"] > 1176):
            continue
        key = "@" + sha256(label.encode()).hexdigest()[:23]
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
    if (rectangles(image) or seen(image, "title") or (not allow_download and seen(image, "download"))
            or protected_game(recognize(image) if rows is None else rows)):
        raise UnsafeMenu("遊戲畫面需要持有人核對，沒有傳送畫面。")
    safe = model_image(image)
    safe[-24:] = 0
    return safe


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
        self.completed = deque(maxlen=5)
        self.retry = False
        self.landmark = None
        self.landmarks = {}

    reset = progress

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
        if self.pending and self.pending.image is not None and same_menu(self.pending.image, safe):
            self._local(self.pending.action, "rejected", "no_progress")
            return WAIT
        if self.frames and self.wait_until and at < self.wait_until and same_menu(self.frames[-1].image, safe):
            return WAIT
        self.wait_until = None
        self.frames.observe(safe, seq, at)
        self.goal, self.options, self.phase = goal, options, phase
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
            step = memory.recommend(self.key, safe, self.landmarks)
            hint = memory.hint(step, None if phase == "login" else self.last_action)
            self.hint = hint if isinstance(hint, str) else ""
            if self.hint:
                self._local("rescan", "proposed", "memory_hit")
            if (isinstance(step, tuple) and self.review_source != "model"
                    and os.getenv("DRAPO_MENU_RECOVERY") != "off"):
                from .vmos_unknown import learned_recovery
                action, destination, landmark = step
                self.learned = learned_recovery(self.frames, action, destination, phase=phase, options=options, rows=rows)
                if self.learned:
                    self.landmark = landmark
                    return Decision("unknown", 0, 0, None)
        if self.review_source == "model" or self.misses and self.duplicates:
            return self._handoff(image)
        decision = reader(image, goal=goal, options=options, last_action=self.last_action,
                          screen_log=screen_log, history=tuple(self.frames), hint=self.hint,
                          timeout=min(4., self._remaining()))
        self._remaining()
        choice = decision.choice
        if choice == "stop":
            self.reset()
            return decision
        if choice == "wait":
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
        if step.image is None:
            if step.source == cue and step.action != "scroll":
                return False
            self.memory.record(step.source, step.action, cue)
            return True
        # Commit the path only when the task independently verifies its destination.
        self.completed.append((step, cue))
        for prior, destination in self.completed:
            if self.memory is not None:
                self.memory.learn(prior.source, prior.image, prior.action, destination,
                                  expires_at=prior.expires_at, landmark=prior.landmark)
            self._local(prior.action, "verified")
        self.completed.clear()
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
            raise UnsafeMenu("遊戲畫面需要持有人核對，沒有操作。")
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
        if decision.choice == "resume":
            self.review_source = None
            return WAIT
        if decision.choice == "wait":
            self.wait_until = self.frames[-1].at + MENU_MAX_AGE
            return WAIT
        point = getattr(decision, "landmark", None)
        if point:
            x, y = point[0] * 540, point[1] * 1200
            matches = [key for key, (left, top, w, h) in self.landmarks.items()
                       if left <= x < left + w and top <= y < top + h]
            if len(matches) == 1:
                self.landmark = matches[0]
        return decision

    def recovery(self, deadline=None):
        """Freeze the request so a late reply cannot read a newer session's frames."""
        from .vmos_unknown import recover

        if deadline is not None:
            self.until = min(self.until, deadline)
        remaining = self._remaining() - 1  # Leave time to observe again after a reply.
        if remaining <= 0:
            raise NavigationIncomplete("沒有足夠時間重新核對選單，沒有操作。")
        if os.getenv("DRAPO_MENU_RECOVERY") == "off":
            raise NavigationIncomplete("選單恢復已停用，沒有操作。")
        frames = tuple(self.frames)
        if self.learned:
            proposal = self.learned
            self.review_source = "local"
            self._local(proposal.choice, "proposed", "memory_hit")
            return lambda: proposal
        self.review_source = "model"
        goal = self.goal + (" The previous call was malformed. No input was sent." if self.retry else "")
        return partial(recover, frames, goal=goal, options=self.options, last_action=self.last_action,
                       hint=self.hint, phase=self.phase, screen_log=self.log, timeout=min(30., remaining))

    def ground(self, decision, image, *, seq, at):
        """A new local observation may veto, never move, the proposed target."""
        from .vmos_unknown import ground_recovery

        self._remaining()
        prior = self.frames[-1]
        now = self.clock()
        if seq <= prior.seq or not prior.at <= at <= now or now - prior.at > MENU_MAX_AGE:
            self._local(decision.choice, "rejected", "stale")
            return None
        safe = _masked(image)
        if decision.choice == "scroll" and not hasattr(decision, "expected"):
            matched = _still(prior.image, safe, decision.box)
        else:
            matched = ground_recovery(decision, prior.image, safe)
        if not matched:
            self._local(decision.choice, "rejected", "menu_changed")
            return None
        self._remaining()
        if self.clock() - prior.at > MENU_MAX_AGE:
            self._local(decision.choice, "rejected", "stale")
            return None
        return _gesture(_VIEW, decision.box, "scroll" if decision.choice == "scroll" else "tap")

    def acknowledge(self, decision):
        self._local(decision.choice, "acknowledged")
        self.expect(decision.choice)

    def expect(self, action):
        if self.pending and self.pending.image is not None:
            # The next grounded foreground control identifies the intervening dialog.
            if action in ("notice", "download", "category"):
                self.completed.append((self.pending, action))
        self.pending = Step(self.key, action, self.frames[-1].image, self.expires_at, self.landmark)
        self.frames.clear()
        self.wait_until = None
        self.misses = 0
