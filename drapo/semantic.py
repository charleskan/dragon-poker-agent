"""Semantic dispatch and guardrails shared by inventory, discovery and battle."""

from dataclasses import dataclass

import cv2 as cv

from .runtime import LOGIN_NOTICES, RETRY_PAGES, Runs


# Detectors have already identified these cues. Routing a known cue is a
# lookup, even on the first turn or with no network / model installed.
GROUPS = {
    "login": (
        "start",
        "startup_retry",
        "startup_timeout",
        "daily_bonus",
        "collab_bonus",
        "clear_notice",
    ),
    "lobby": ("home", "special", "dungeon"),
    "events": ("event_list", "collab", "difficulty", "depart", "grassland", "everyone", "area", "stage"),
    "inventory": ("cards", "deck", "sp"),
    "battle": ("hand",),
    "results": ("results", "teammates", "level_energy", "defeat", "clear"),
    "loading": ("asset20", "asset21", "progress"),
    "recovery": ("download_error", "unknown_size", "unknown"),
}
HANDLERS = {cue: handler for handler, cues in GROUPS.items() for cue in cues}


@dataclass(frozen=True)
class Decision:
    handler: str
    origin: str = "local"


class Router:
    """One session and one window. Known handlers always take priority."""

    def __init__(self, notify=None, advisor=None):
        self.notify = notify
        self.advisor = advisor
        self.agent = None
        self.known = None
        self.window = None
        self.last = None
        self.counts = {"local": 0, "recovery": 0}
        self.reset_unknown()

    def reset_unknown(self):
        self.prior = None
        self.same = self.attempts = 0

    def decide(self, cue):
        cue = cue if cue in HANDLERS else "unknown"
        decision = Decision(HANDLERS[cue])
        if decision.handler != "recovery":
            self.known = cue
        if decision.handler != "recovery" and self.attempts:
            self.reset_unknown()
        # Compute motion and publish telemetry only at state transitions.
        window = self.window
        repeated = bool(
            window
            and len(window.items) >= 2
            and window.items[-2].cue == cue
            and window.items[-1].cue == cue
        )
        signature = (cue, repeated, window.epoch if window else None)
        if (
            self.agent
            and self.agent.pending
            and repeated
            and decision.handler in ("lobby", "events", "inventory")
            and window.stable(window.items[-1].received)
        ):
            self.agent.resumed(cue, window.trace_facts())
        if self.last != signature:
            self.last = signature
            self.counts["local"] += 1
            if decision.handler == "recovery":
                self.counts["recovery"] += 1
            if self.notify:
                self.notify(cue, decision, window.facts() if window else {})
        return decision

    def dispatch(self, cue, handlers, *args):
        handler = handlers.get(self.decide(cue).handler) or handlers["recovery"]
        return handler(*args)

    def playing(self, board, page, can_play):
        if board is not None:
            self.decide("hand")
            return (board if can_play else None), None
        if page and self.decide(page[0]).handler in ("results", "lobby", "events", "login"):
            return None, page
        return None, None

    def recover(self, image, *, loading=False, protected=False, verify=None):
        """Only verified menus may request an action. Timed turns are asynchronous."""
        self.decide("unknown")
        self.attempts += 1
        if self.attempts > 6 or protected:
            return "stop"
        if loading:
            self.prior = None
            self.same = 0
            return "wait"
        thumb = cv.resize(image, (54, 120), interpolation=cv.INTER_AREA)[12:106]
        moving = self.prior is None or cv.absdiff(self.prior, thumb).mean() > 4
        self.prior = thumb
        self.same = 0 if moving else self.same + 1
        if self.same < 2:
            return "rescan"
        if not (self.agent or self.advisor) or verify is None or not verify():
            return "stop"
        if self.agent:
            self.reset_unknown()
            return self.agent.request(
                image=image, route=self.known, window=self.window.trace_facts() if self.window else {}
            )
        # Consume the budget before the request. A later known page, new
        # lease sequence or reconnect must never renew it within this job.
        advisor, self.advisor = self.advisor, None
        action = advisor(image)
        self.prior = None
        self.same = 0
        return action if action in ("wait", "rescan") else "stop"


class Journey(Runs):
    """Permit re-entry at recognized menus without replaying intermediate taps.

    Role verification and an acknowledged, funded difficulty selection form
    a one-use departure permit. A different menu invalidates it. A network
    reset requires a fresh account match. Never resume an unrelated battle.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.permit = False

    def allowed(self, page):
        if not page:
            return True
        name = page[0]
        if not self.steps or self.returning or self.in_battle:
            return super().allowed(page)
        if name in LOGIN_NOTICES:
            return True
        if name in RETRY_PAGES:
            return self.startup_retries < 2
        if name == "start":
            return True
        if name == self.home:
            return self.started < self.limit
        if not self.home_verified or self.started >= self.limit:
            return False
        if name == self.confirm:
            return self.permit
        return name in self.menus

    def retry_state(self, page, now):
        if page and (not self.steps or page[0] not in (self.confirm, self.steps[-2])):
            self.permit = False
        if page and page[0] in RETRY_PAGES and not self.in_battle and not self.returning:
            self.entered_menu = False
            self.home_verified = False
            self.permit = False
        return super().retry_state(page, now)

    def commit(self, page):
        if page and page[0] in ("start", *RETRY_PAGES):
            self.home_verified = False
            self.entered_menu = False
        self.permit = bool(page and self.steps and page[0] == self.steps[-2] and self.home_verified)
        super().commit(page)
