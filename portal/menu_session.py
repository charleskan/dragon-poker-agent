"""One owned, non-combat menu step. Only callers can operate a phone."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from functools import partial
import os
import time

import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.jev import Decision
from drapo.jev_engine import model_image
from drapo.jev_screen import _gesture, _still
from drapo.registration import Unrecognized, recognize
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


def _masked(image, rows=None):
    if (rectangles(image) or seen(image, "title") or seen(image, "download")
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
        self.reviewed = False
        self.pending = None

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
            safe = _masked(image, rows)
        except Unrecognized as exc:
            reason = "protected" if isinstance(exc, UnsafeMenu) else "unavailable"
            self._local("stop", "rejected", reason)
            self.reset()
            raise
        self.frames.observe(safe, seq, at)
        self.goal, self.options, self.phase = goal, options, phase
        self.memory, self.last_action = memory, last_action
        self.key = f"{phase}:{goal}"
        self.expires_at = None
        if event:
            self.key += f":{event['title']}:{event['until']}"
            self.expires_at = datetime.fromisoformat(event["until"])
        hint = memory.hint_for(self.key, safe) if memory is not None else ""
        self.hint = hint if isinstance(hint, str) else ""
        if self.hint:
            self._local("rescan", "proposed", "memory_hit")
        decision = reader(image, goal=goal, options=options, last_action=last_action,
                          screen_log=screen_log, history=tuple(self.frames), hint=self.hint,
                          timeout=min(4., self._remaining()))
        self._remaining()
        choice = decision.choice
        if choice == "stop":
            self.reset()
            return decision
        if choice == "wait":
            return WAIT
        if choice == "unknown":
            self.misses += 1
            if self.misses == 1:
                return WAIT
            if self.reviewed:
                raise NavigationIncomplete("重新觀察後仍未辨認選單，沒有重送操作。")
            if screen_log is not None:
                screen_log.unknown(phase, image=image)
            return decision
        if self.pending and same_menu(self.pending[0], safe):
            self._local(self.pending[1], "rejected", "no_progress")
            raise NavigationIncomplete("操作後選單沒有改變，沒有重送。")
        return decision

    def observed(self, cue):
        """Only a destination verified by the calling task can confirm an input."""
        if self.pending is None:
            return
        source, action, expected, key, expires = self.pending
        self.pending = None
        if expected == "menu" or cue == expected:
            self._local(action, "verified")
            if self.memory is not None:
                self.memory.learn(key, source, action, expected, expires_at=expires)
            self.reviewed = False
            self.until = self.clock() + STEP_LIMIT
            if self.deadline is not None:
                self.until = min(self.until, self.deadline)
        else:
            if self.memory is not None:
                self.memory.contradict(key, source, action, expected)
            self._local(action, "rejected", "mismatch")
        if self.log is not None:
            self.log.known()

    def review(self):
        decision = self.recovery()()
        if decision.choice == "stop":
            raise UnsafeMenu("遊戲畫面需要持有人核對，沒有操作。")
        if decision.choice == "unknown":
            raise NavigationIncomplete("未能辨認目前遊戲選單，沒有操作。")
        return decision

    def recovery(self, deadline=None):
        """Freeze the request so a late reply cannot read a newer session's frames."""
        from .vmos_unknown import learned_recovery, recover

        if deadline is not None:
            self.until = min(self.until, deadline)
        remaining = self._remaining() - 1  # Leave time to observe again after a reply.
        if self.reviewed or remaining <= 0:
            raise NavigationIncomplete("沒有足夠時間重新核對選單，沒有操作。")
        self.reviewed = True
        if os.getenv("DRAPO_MENU_RECOVERY") == "off":
            raise NavigationIncomplete("選單恢復已停用，沒有操作。")
        frames = tuple(self.frames)
        if self.hint:
            choice = self.memory.recommend(self.key, frames[-1].image)
            if choice:
                proposal = learned_recovery(frames, *choice, phase=self.phase, options=self.options)
                if proposal:
                    self._local(proposal.choice, "proposed", "memory_hit")
                    return lambda: proposal
        return partial(recover, frames, goal=self.goal, options=self.options, last_action=self.last_action,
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
        self.pending = (self.frames[-1].image, decision.choice, getattr(decision, "expected", "menu"),
                        self.key, self.expires_at)
        self.frames.clear()
        self.misses = 0
