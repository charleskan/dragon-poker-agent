"""One in-flight request per stream. Only the stream can send input."""
import asyncio

from portal.menu_session import device_action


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
