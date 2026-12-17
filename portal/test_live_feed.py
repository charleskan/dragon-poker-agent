"""Exercise the real publisher thread without a handset or database."""
from datetime import timedelta
from threading import Event, current_thread
from time import monotonic, sleep
from unittest.mock import Mock, patch, sentinel

from django.test import SimpleTestCase
from django.utils import timezone

from . import live_feed


class FeedTests(SimpleTestCase):
    def setUp(self):
        self.now = timezone.now()
        self.clock = self.enterContext(patch.object(live_feed, "monotonic", return_value=100.0))
        wall = self.enterContext(patch.object(live_feed, "timezone"))
        wall.now.side_effect = lambda: self.now + timedelta(seconds=self.clock.return_value - 100)
        self.connections = self.enterContext(patch.object(live_feed, "connections"))
        self.enterContext(patch.object(live_feed, "close_old_connections"))
        self.encode = self.enterContext(patch.object(live_feed, "encode_preview", return_value=b"jpeg"))
        self.publish = self.enterContext(patch.object(live_feed.live_preview, "publish"))
        self.feed = live_feed.Feed("job", "current")
        self.image = Mock()
        self.image.copy.return_value = sentinel.copy
        self.addCleanup(self.shutdown)

    def shutdown(self):
        thread = self.feed._thread
        self.feed.close()
        if thread:
            thread.join(2)
            self.assertFalse(thread.is_alive())

    def watch(self):
        self.feed.watch("current", self.now + timedelta(seconds=30))

    def submit(self, phase="battle"):
        # A handoff may deliberately skip a frame if the coordinator holds the lock.
        self.image.copy.reset_mock()
        deadline = monotonic() + 2
        while not self.image.copy.called:
            self.feed(self.image, self.clock.return_value, phase)
            self.assertLess(monotonic(), deadline)
            sleep(.001)

    def drained(self):
        deadline = monotonic() + 2
        while self.feed._pending is not None:
            self.assertLess(monotonic(), deadline)
            sleep(.001)

    def test_without_a_current_viewer_no_thread_or_copy(self):
        for scope, until in ((None, None), ("other", self.now + timedelta(seconds=6)), ("current", self.now)):
            self.feed.watch(scope, until)
            self.feed(self.image, 100, "battle")
            self.assertIsNone(self.feed._thread)
        self.watch()
        for phase in ("transfer", "home", "unknown", "login"):
            self.feed(self.image, 100, phase)
        self.clock.return_value = 111
        for captured in (99, 101, 112, float("nan"), None):
            self.feed(self.image, captured, "battle")
        thread = self.feed._thread
        self.feed.watch(None, None)
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.connections.close_all.assert_called()
        self.feed.close()
        self.watch()
        self.feed(self.image, 111, "results")
        self.assertIsNone(self.feed._thread)
        self.image.copy.assert_not_called()

    def test_copy_and_time_are_preserved_with_no_backlog_or_game_thread_io(self):
        entered, resume = Event(), Event()
        self.addCleanup(resume.set)
        threads = []

        def encode(image, phase):
            threads.append(current_thread())
            entered.set()
            return b"jpeg" if resume.wait(2) else None

        self.encode.side_effect = encode
        self.publish.side_effect = lambda *args: threads.append(current_thread())
        self.watch()
        self.submit()
        self.assertTrue(entered.wait(2))
        self.clock.return_value += 3
        self.feed(self.image, 103, "battle")
        self.watch()
        self.image.copy.assert_called_once()
        resume.set()
        self.drained()
        self.encode.assert_called_once_with(sentinel.copy, "battle")
        self.publish.assert_called_once_with("job", "current", self.now, b"jpeg")
        self.assertEqual(threads, [self.feed._thread] * 2)

    def test_rate_limit_and_recovery_from_dropped_frames(self):
        self.watch()
        self.encode.side_effect = [None, RuntimeError("encoder"), b"jpeg", b"last"]
        self.publish.side_effect = [RuntimeError("publish"), True]
        for step in range(4):
            self.clock.return_value = 100 + 2.5 * step
            self.submit("results")
            self.drained()
            self.clock.return_value += 2.49
            self.feed(self.image, self.clock.return_value, "results")
            self.image.copy.assert_called_once()
        self.assertEqual(self.encode.call_count, 4)
        self.assertEqual(self.publish.call_count, 2)
        self.publish.assert_called_with("job", "current", self.now + timedelta(seconds=7.5), b"last")

    def test_recheck_viewer_and_frame_age_after_encoding(self):
        def encode(image, phase):
            self.clock.return_value += 3
            if self.encode.call_count == 1:
                self.feed.watch("other", self.now + timedelta(seconds=20))
                self.watch()
            elif self.encode.call_count == 2:
                self.clock.return_value += 8
            else:
                self.feed.close()
            return b"late"

        self.encode.side_effect = encode
        self.watch()
        for _ in range(3):
            self.submit()
            self.drained()
        self.assertEqual(self.encode.call_count, 3)
        self.publish.assert_not_called()
