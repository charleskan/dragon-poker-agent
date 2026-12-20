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


class BattleObserver:
    """Hands interrupt immediately. Review settled changes and stalled battles."""

    SETTLE = .75
    REVIEW = 30.

    def __init__(self):
        self.anchor = self.reviewed = None
        self.motion = False
        self.expected = 0

    def ready(self, frame, session, memory):
        at = frame.at
        if self.anchor is None:
            self.anchor = frame
            self.review_at = at + self.REVIEW
            return False

        # Compare against the start of the interval so slow fades cannot pass
        # as a static view. Use the small, already downsampled stream images.
        if not same_menu(self.anchor.pixels, frame.pixels):
            if not self.motion:
                duration = session.begin_battle_wait(memory, self.anchor.at)
                # Allow the expected animation time before counting inactivity.
                # Repeated bursts cannot keep moving the review deadline.
                self.expected = (duration or 0) / 1000
                self.motion = True
            self.anchor = frame
        stable = at - self.anchor.at >= self.SETTLE
        if stable and self.motion:
            session.finish_wait('results')
            self.motion = False

        # A different stable view wakes the agent or memory early. Animation
        # and a still waiting screen only need occasional no-progress review.
        waiting = (session.wait_until is not None and self.reviewed is not None
                   and same_menu(self.reviewed, frame.pixels))
        if not stable or waiting:
            if at < max(self.review_at + self.expected, session.wait_until or 0):
                return False
            if self.motion:
                session.motion_timeout()
                self.motion = False

        session.wait_until = None
        self.anchor = frame
        self.expected = 0
        self.reviewed = frame.pixels
        self.review_at = at + self.REVIEW
        return True
