"""One optional, lossy preview publisher for a verified handset session."""
from datetime import timedelta
from threading import Condition, Thread
from time import monotonic

from django.db import close_old_connections, connections
from django.utils import timezone

from . import live_preview
from .preview_image import encode_preview


class Feed:
    """Dispatch signals demand. The handset never waits for encoding or database I/O."""

    def __init__(self, job_id, scope):
        self.job_id, self.scope = job_id, scope
        self._ready = Condition()
        self._thread = self._pending = None
        self._since = self._until = self._next = 0.0
        self._closed = False

    def watch(self, scope, until):
        with self._ready:
            if self._closed:
                return
            now = monotonic()
            if self._until <= now:
                self._since = now
            seconds = (until - timezone.now()).total_seconds() if scope and scope == self.scope and until else 0
            self._until = now + seconds
            if seconds <= 0:
                self._ready.notify()
            elif self._thread is None:
                self._thread = Thread(target=self._run, name="Drapo live preview", daemon=True)
                try:
                    self._thread.start()
                except RuntimeError:
                    self._thread = None

    def close(self):
        with self._ready:
            self._closed = True
            self._until = 0
            self._ready.notify()

    def _fresh(self, captured, now):
        return self._since <= captured <= now < self._until and now - captured < live_preview.FRESH.total_seconds()

    def __call__(self, image, captured, phase):
        if not self._ready.acquire(blocking=False):
            return
        try:
            now = monotonic()
            if (self._thread is not None and self._pending is None and now >= self._next
                    and phase in live_preview.PHASES and self._fresh(captured, now)):
                self._pending = image.copy(), captured, phase
                self._next = now + 2.5
                self._ready.notify()
        except Exception:
            # A failed preview must never interrupt a turn.
            pass
        finally:
            self._ready.release()

    def _deliver(self, image, captured, phase):
        with self._ready:
            if not self._fresh(captured, monotonic()):
                return
        jpeg = encode_preview(image, phase)
        if not jpeg:
            return
        close_old_connections()
        with self._ready:
            now = monotonic()
            if not self._fresh(captured, now):
                return
            captured_at = timezone.now() - timedelta(seconds=now - captured)
        live_preview.publish(self.job_id, self.scope, captured_at, jpeg)

    def _run(self):
        try:
            while True:
                with self._ready:
                    if self._pending is None:
                        self._ready.wait(timeout=max(0, self._until - monotonic()))
                    if self._until <= monotonic():
                        self._thread = self._pending = None
                        return
                if self._pending is None:
                    # The viewer renewed but no turn arrived during the last lease.
                    connections.close_all()
                    continue
                try:
                    # Keep the one slot occupied through publication. No queue of stale turns.
                    self._deliver(*self._pending)
                except Exception:
                    # Neither provider errors nor frame contents belong in logs.
                    connections.close_all()
                finally:
                    with self._ready:
                        self._pending = None
        finally:
            connections.close_all()
