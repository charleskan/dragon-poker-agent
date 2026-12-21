"""One in-flight request per stream. Only the stream can send input."""
import asyncio

from portal.menu_session import device_action
from portal.vmos_observer import same_menu


class MenuStep:
    def __init__(self, seq, request):
        self.seq = seq
        self.task = asyncio.create_task(asyncio.to_thread(request))

    def discard(self):
        # Cancelling to_thread cannot stop HTTP. Keep the slot until the response arrives.
        self.task.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        return self.task

    def action(self, decision):
        return device_action(decision.gesture())


class ScreenObserver:
    """Hands interrupt immediately. Review settled changes and stalled transitions."""

    SETTLE = .75
    REVIEW = 30.
    # Interactive menus can have perpetual background motion.
    NAV_REVIEW = 3.
    PROBE_INTERVAL = .25

    def __init__(self, previous=None):
        self.anchor = None
        self.reviewed = previous
        self.motion = False
        self.expected = 0
        self.next_probe = 0
        self.transition_until = 0

    async def review(self, frame, image, session, memory, *, battle):
        """Probe only prepared targets while the full-screen observer is waiting."""
        if self.ready(frame, session, memory, battle=battle):
            return True
        if not session.predictions or frame.at < self.next_probe:
            return False
        self.next_probe = frame.at + self.PROBE_INTERVAL
        if not await asyncio.to_thread(session.predict, image):
            return False
        if self.motion:
            session.finish_wait("results")
            self.motion = False
        session.wait_until = None
        self.reviewed = frame.pixels
        return True

    def ready(self, frame, session, memory, *, battle=True):
        at = frame.at
        interval = self.REVIEW if battle else self.NAV_REVIEW
        if self.anchor is None:
            self.anchor = frame
            self.review_at = at + interval
            if not battle and session.pending:
                replay = session.pending.replay
                edge = memory.edges.get(replay, {}) if replay is not None else {}
                # A fresh demonstration can still predict the next control.
                # Use the shortest matching transition without claiming a replay.
                duration = edge.get("duration_ms") or min(
                    (ms for _, _, ms in session.predictions.values() if ms), default=0)
                self.expected = duration / 1000
                end = session.pending.sent_at + self.expected
                self.review_at = max(self.review_at, end)
                if session.predictions or edge.get("object") == "battle":
                    self.transition_until = end
            return False

        # Compare against the start of the interval so slow fades cannot pass
        # as a static view. Use the small, already downsampled stream images.
        if not same_menu(self.anchor.pixels, frame.pixels):
            if battle and not self.motion:
                duration = session.begin_battle_wait(memory, self.anchor.at)
                # Allow the expected animation time before counting inactivity.
                # Repeated bursts cannot keep moving the review deadline.
                self.expected = (duration or 0) / 1000
                self.motion = True
            self.anchor = frame
        # A loading screen can settle before the next control. The stream still
        # checks every frame for a board, and review() probes predicted targets.
        if not battle and at < self.transition_until:
            return False
        stable = at - self.anchor.at >= self.SETTLE
        if stable and self.motion:
            session.finish_wait('results')
            self.motion = False

        # A different stable view wakes the agent or memory early. Animation
        # and a still waiting screen only need occasional no-progress review.
        waiting = ((session.wait_until is not None or self.expected and not battle)
                   and self.reviewed is not None and same_menu(self.reviewed, frame.pixels))
        if not stable or waiting:
            review = self.review_at + self.expected if battle else self.review_at
            if at < max(review, session.wait_until or 0):
                return False
            if not battle:
                memory.nav_miss("wait_expired")

        # Reviewing motion is not its outcome. A model wait can span several
        # reviews before a hand, a settled screen or an actual input arrives.
        session.wait_until = None
        self.anchor = frame
        if not self.motion:
            self.expected = 0
        self.reviewed = frame.pixels
        self.review_at = at + interval
        return True


BattleObserver = ScreenObserver
