"""A single idle-menu proposal. Only the stream loop can dispatch it."""
import asyncio

import cv2 as cv

from portal.menu_session import device_action

from .jev_screen import _still


class MenuStep:
    """The model runs off the live path and cannot send input."""

    def __init__(self, sample, deadline, request):
        self.seq = sample.sequence
        self.pixels = sample.pixels
        self.deadline = deadline
        self.task = asyncio.create_task(asyncio.to_thread(request))
        self.decision = self.action = None

    def cancel(self):
        if not self.task.cancel() and not self.task.cancelled():
            self.task.exception()  # A late result can no longer apply to this session.

    async def poll(self, frame, session, verify, window, clock):
        """Require new video after both the proposal and the local target check."""
        # A dialog appearing and then going away still invalidates the request.
        change = cv.absdiff(self.pixels, window.items[-1].pixels)
        if change.mean() > 5 or cv.blur(change, (3, 3)).max() > 90:
            self.cancel()
            return "changed"
        if not self.task.done():
            return
        if self.decision is None:
            self.decision = session.accept(self.task.result())
            if self.decision.choice == "finish":
                return "wait"
            if self.decision.choice in ("stop", "wait", "unknown"):
                return self.decision.choice
            await asyncio.to_thread(verify)
            window.reset(clock())
            return
        if window.facts()["motion"] != "steady" or clock() - frame.captured > window.max_age:
            return
        if self.action is None:
            self.reference = frame.image.copy()
            self.deadline = min(self.deadline, frame.captured + 2.6)
            gesture = await asyncio.to_thread(session.ground, self.decision, self.reference,
                                              seq=frame.number, at=frame.captured)
            if not gesture:
                return "changed"
            if self.decision.choice in ("select_level", "confirm_departure"):
                return "proposal"
            self.action = device_action(gesture)
            await asyncio.to_thread(verify)
            window.reset(clock())
            return
        if not _still(self.reference, frame.image, self.decision.box):
            return "changed"
        return "ready"
