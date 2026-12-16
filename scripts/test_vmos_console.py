"""Local trial event lifecycle without sockets, credentials or a handset."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from scripts.vmos_console import Offer


class TrialEvents(TestCase):
    def setUp(self):
        self.offer = Offer(False, after_transfer=True)
        self.offer.started = True
        self.stream = self.offer.events()
        self.addCleanup(self.stream.close)
        self.addCleanup(self.offer.close_streams)

    def read(self):
        event = next(self.stream)
        self.assertTrue(event.startswith("data: ") and event.endswith("\n\n"))
        self.assertNotIn(self.offer.token, event)
        return json.loads(event.removeprefix("data: "))

    @patch("builtins.print")
    def test_only_latest_display_message_then_completion(self, _):
        self.assertEqual(self.read(), {"message": self.offer.message, "done": False})
        self.offer.report("first")
        self.offer.report("second\nline")
        self.assertEqual(self.read(), {"message": "second\nline", "done": False})
        self.offer.run()
        self.assertEqual(self.read(), {"message": self.offer.message, "done": True})
        self.assertIsNone(next(self.stream, None))

    def test_idle_heartbeat_and_rotation(self):
        with patch("scripts.vmos_console.time.monotonic", side_effect=[0, 0, 10, 60]):
            self.read()
            with patch.object(self.offer.changed, "wait_for", return_value=False) as wait:
                self.assertEqual(next(self.stream), ": ping\n\n")
                self.assertEqual(wait.call_args.kwargs["timeout"], 10)
            self.assertIsNone(next(self.stream, None))

    def test_shutdown_wakes_a_blocked_reader(self):
        self.read()
        blocked = Event()
        wait = self.offer.changed.wait

        def entered(timeout):
            blocked.set()
            return wait(timeout)

        with patch.object(self.offer.changed, "wait", side_effect=entered), ThreadPoolExecutor(1) as pool:
            reader = pool.submit(next, self.stream, None)
            try:
                self.assertTrue(blocked.wait(2))
            finally:
                self.offer.close_streams()
            self.assertIsNone(reader.result(timeout=2))
