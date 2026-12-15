"""Non-blocking fallback for an anchored turn whose ranks OpenCV cannot resolve."""

import asyncio
from threading import Event
from time import monotonic

from .agent_input import Proposal, turn_view, dispatched, rank_strips
from .agent_trace import picture
from .policy import LABELS


class TurnFallback:
    def __init__(self, agent, stop, clock=monotonic):
        self.agent = agent
        self.stop = stop
        self.clock = clock
        self.shutdown = Event()
        self.task = self.response = self.prior = self.watching = None
        self.latched = False
        self.invalid = None

    def cancelled(self):
        return self.shutdown.is_set() or self.stop.is_set() or self.agent.cancelled()

    def refuse(self, reason):
        self.response.trace.close(reason)
        self.agent.report(reason)
        self.response = None
        self.invalid = None

    def result(self, verified, *, image=None, anchor=None, window=None, elapsed=None):
        if self.watching:
            outcome = "played" if verified else "unverified"
            evidence = {}
            if verified and image is not None and anchor is not None:
                sample = rank_strips(image, anchor)
                if sample:
                    evidence["image"] = picture(sample[1])
                evidence["afterAckMs"] = elapsed
                if window is not None:
                    evidence["window"] = window.trace_facts()
            self.watching.close(outcome, **evidence)
            self.agent.report(outcome)
            self.watching = None

    async def close(self):
        self.shutdown.set()
        if self.task:
            reply = await self.task
            if isinstance(reply, Proposal):
                self.response = reply
            self.task = None
        if self.response:
            self.refuse(self.invalid or "cancelled")
        self.result(False)

    async def observe(
        self,
        *,
        frame,
        at,
        detail,
        skills,
        window,
        gate,
        eligible,
        local,
        deadline,
        phone,
        foreground,
        reconnects,
    ):
        """Return an acknowledged swipe only. Local engine progress always wins."""
        from .stream import within_turn

        if gate.since is None:
            self.latched = False
        in_flight = self.task is not None or self.response is not None
        if not in_flight and (not self.agent.available or self.latched):
            return None
        view = None
        if (
            eligible
            and not local
            and not gate.locked
            and gate.since is not None
            and window.items
            and window.items[-1].at == at
            and window.items[-1].cue == "unknown"
        ):
            view = turn_view(frame.image, detail, skills)
        now = self.clock()

        if not in_flight:
            if (
                not view
                or view.ticks < 4
                or now - at > 0.35
                or now - gate.since > 1.95
                or self.cancelled()
                or now >= deadline
            ):
                self.prior = None
                return None
            if self.prior is None or at - self.began > 0.52 or not self.prior.matches(view):
                self.prior = view
                self.began = at
                return None
            # Allow local card animation to settle. Do not spend a call on a single miss.
            if at - self.began < 0.25 or len(window.tail()) < 3:
                return None
            self.latched = True
            self.anchor = gate.since
            self.original = view
            self.prior = None
            self.seq = frame.seq
            self.reconnects = reconnects
            self.last = at
            self.invalid = None
            loop = asyncio.get_running_loop()
            # This worker may finish long after the turn. All UI changes are
            # marshalled back onto the stream thread.
            self.task = asyncio.create_task(
                asyncio.to_thread(
                    self.agent.request,
                    turn=view,
                    route="hand",
                    window=window.trace_facts(),
                    cancel=self.cancelled,
                    report=lambda status: loop.call_soon_threadsafe(self.agent.report, status),
                )
            )
            return None

        if not self.invalid:
            if self.cancelled():
                self.invalid = "cancelled"
            elif local:
                self.invalid = "superseded"
            elif now >= deadline or now - self.anchor > 4.1 or now - self.began > 3.6:
                self.invalid = "expired"
            elif (
                self.seq != frame.seq
                or self.reconnects != reconnects
                or self.anchor != gate.since
                or not self.original.matches(view)
                or at - self.last > 0.52
                or now - at > 0.35
            ):
                self.invalid = "target_changed"
        self.last = at

        if self.task:
            if not self.task.done():
                return None
            reply = self.task.result()
            self.task = None
            if not isinstance(reply, Proposal):
                self.invalid = None
                return None
            self.response = reply
            if self.invalid:
                self.refuse(self.invalid)
                return None
            # Collect two new matching observations after the response and
            # foreground check. Never authorize a gesture from pre-call pixels.
            await asyncio.to_thread(foreground, phone)
            self.fence = self.clock()
            self.confirm = None
            self.last = self.fence
            return None

        if self.invalid:
            self.refuse(self.invalid)
            return None
        if at < self.fence:
            return None
        if self.confirm is None:
            self.confirm = at
            return None
        if at - self.confirm < 0.065:
            return None
        proposal = self.response
        slot = view.targets.get(proposal.choice)
        if (
            slot not in view.board.enabled
            or view.ticks < 3
            or at - self.confirm > 0.38
            or not within_turn(now - self.began, now - self.anchor, view.ticks)
            or not proposal.view.matches(view)
            or self.cancelled()
        ):
            self.refuse("expired")
            return None
        action = view.board.swipe(slot, frame.width, frame.height)

        def too_late():
            t = self.clock()
            if self.cancelled():
                return "cancelled"
            if (
                t - at > 0.28
                or t >= deadline
                or not within_turn(t - self.began, t - self.anchor, view.ticks)
            ):
                return "expired"

        if reason := too_late():
            self.refuse(reason)
            return None
        proposal.trace.add(
            "validated",
            sequence=frame.seq,
            ticks=view.ticks,
            slot=slot,
            anchor=view.board.y,
            image=picture(view.png),
            turnAgeMs=round((now - self.anchor) * 1000),
            window=window.trace_facts(),
        )
        self.response = None
        seq = await asyncio.to_thread(dispatched, phone, frame, action, proposal.trace, too_late)
        if seq is None:
            self.agent.report(proposal.trace.outcome)
            return None
        self.agent.report("ack")
        self.watching = proposal.trace
        gate.locked = True
        gate.last_page = None

        def label(rank):
            return LABELS[rank] if rank else "?"

        info = dict(
            hand=list(map(label, view.board.hand)),
            field=list(map(label, view.board.field)),
            pick={"slot": slot, "rank": label(view.board.hand[slot - 1])},
            action=action,
            reason="recovery_agent",
            total_ms=round((self.clock() - self.began) * 1000),
        )
        return seq, view.board, slot, info
