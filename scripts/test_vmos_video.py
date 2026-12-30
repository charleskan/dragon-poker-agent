import asyncio
from collections import deque
from contextlib import contextmanager
from fractions import Fraction
from queue import Empty, Queue
import struct
from threading import Event
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

import numpy as np

from drapo.stream import Latest, VideoLost, presentation
from drapo.window import FrameWindow
from scripts import vmos_video as video


META = struct.pack(">4sII", b"h264", 720, 1600)
BASE = 1 << 40


def packet(flags, data=b"frame"):
    return struct.pack(">QI", flags, len(data)) + data


class VideoFixture:
    def setUp(self):
        self.now = 0
        self.events = deque()
        self.cancel = self.phone_limit = 300_000_000
        self.opened = self.closed = 0
        self.cleanup_error = False
        self.packets = []
        self.width = 720
        self.decoder = SimpleNamespace(decode=self.decode)
        self.enterContext(patch.object(video, "_now", lambda: self.now))
        self.enterContext(patch.object(video, "video_channel", self.channel))
        self.enterContext(patch.object(video.av, "CodecContext", SimpleNamespace(create=lambda *args: self.decoder)))

    @contextmanager
    def channel(self, phone):
        self.opened += 1
        try:
            yield self
        finally:
            self.closed += 1
            if self.cleanup_error:
                raise OSError("unreported cleanup detail")

    def settimeout(self, timeout):
        self.timeout = round(timeout * 1_000_000)

    def recv(self, size):
        if not self.events or self.events[0][0] > self.now + self.timeout:
            self.now += self.timeout
            raise TimeoutError
        at, data = self.events.popleft()
        self.now = max(at, self.now)
        n = min(5, size)
        if len(data) > n:
            self.events.appendleft((at, data[n:]))
        return data[:n]

    def decode(self, raw):
        self.packets.append((bytes(raw), raw.pts, raw.time_base))
        return [SimpleNamespace(width=self.width, height=1600, pts=raw.pts, is_corrupt=False)]

    def observe(self, guard=None):
        phone = SimpleNamespace(deadline=self.phone_limit / 1_000_000)
        return video.observe_video(phone, SimpleNamespace(is_set=guard or (lambda: self.now >= self.cancel)))

    def full_stream(self, count=210):
        self.events.append((0, META + packet(1 << 63, b"S") + packet(1 << 63, b"P")))
        for i in range(count):
            key = 1 << 62 if i == 0 else 0
            self.events.append((100_000 + i * 1_000_000, packet(key | (BASE + i * 1_000_000))))


class VideoTests(VideoFixture, TestCase):
    def test_complete_observation_uses_original_pts_and_never_counts_config(self):
        self.full_stream()
        self.assertEqual(self.observe(), dict(code=0, fresh=210, late=0, span_ms=209000, pts_span_ms=209000,
                                              gap_ms=1000, lag_ms=0, first_ms=100))
        self.assertEqual(self.now, 210_000_000)
        self.assertEqual(self.closed, 1)
        self.assertEqual(self.packets[0], (b"SPframe", BASE, Fraction(1, 1_000_000)))
        self.assertEqual(self.packets[1][0], b"frame")

    def test_header_first_byte_and_backlog_age_are_not_reset_by_decode(self):
        split = packet(BASE + 1_000_000)
        self.events.extend(((0, META + packet(BASE)), (1_000_000, split[:1]), (1_320_001, split[1:]),
                            (2_320_001, packet(BASE + 2_000_000)), (3_320_000, packet(BASE + 3_000_000)),
                            (4_000_000, b"")))
        self.assertEqual(self.observe(), dict(code=3, fresh=2, late=2, span_ms=3320, pts_span_ms=3000,
                                              gap_ms=3320, lag_ms=321, first_ms=0))

    def test_decoder_delay_and_missing_output_are_not_fresh_frames(self):
        def slow(raw):
            self.now += 320_001
            return self.decode(raw)

        self.decoder.decode = slow
        self.events.extend(((0, META + packet(BASE)), (500_000, b"")))
        result = self.observe()
        self.assertEqual((result["fresh"], result["late"], result["lag_ms"]), (0, 1, 321))
        self.decoder.decode = lambda raw: []
        self.events.append((self.now, META + b"".join(packet(BASE + i) for i in range(33))))
        self.assertEqual(self.observe()["code"], 7)

    def test_guard_time_after_first_byte_and_decode_counts_toward_freshness(self):
        def guard():
            if self.now == 100_000:
                self.now += 170_000
            if self.packets and self.now == 270_000:
                self.now += 150_001
            return False

        self.events.extend(((0, META), (100_000, packet(BASE)), (500_000, b"")))
        result = self.observe(guard)
        self.assertEqual((result["fresh"], result["late"], result["lag_ms"]), (0, 1, 321))

    def test_guard_time_cannot_hide_a_stall(self):
        def guard():
            if len(self.packets) == 2:
                self.now += 5_000_000
            return False

        self.events.extend(((0, META + packet(BASE)), (1_000_000, packet(BASE + 1_000_000))))
        result = self.observe(guard)
        self.assertEqual((result["code"], result["fresh"]), (4, 1))

    def test_unexpected_decode_error_only_is_separate_from_cleanup_failure(self):
        with patch.object(self.decoder, "decode", side_effect=RuntimeError("decode")):
            for self.cleanup_error, code in ((False, 7), (True, 8)):
                self.events.append((self.now, META + packet(BASE)))
                self.assertEqual(self.observe()["code"], code)
        self.assertEqual(self.closed, 2)

    def test_bad_headers_rollback_and_native_geometry(self):
        for data, code in ((b"hevc" + META[4:], 5), (struct.pack(">4sII", b"h264", 540, 1200), 5),
                           (META + struct.pack(">QI", BASE, 0), 5),
                           (META + struct.pack(">QI", BASE, 4 * 1024**2 + 1), 5),
                           (META + struct.pack(">QI", 1 << 63, 1024**2 + 1), 5),
                           (META + packet(BASE) + packet(BASE), 6),
                           (META + packet(BASE) + packet(BASE-1), 6),
                           (META + packet(BASE) + packet(BASE+6_000_000), 6),
                           (META + packet(BASE)[:-1], 3)):
            with self.subTest(data=data):
                self.events = deque([(0, data), (0, b"")])
                self.assertEqual(self.observe()["code"], code)
        self.width = 540
        self.events = deque([(0, META + packet(BASE))])
        self.assertEqual(self.observe()["code"], 5)

    def test_first_and_later_stall_and_cancellation_close_channel(self):
        self.events.append((0, META + packet(1 << 63)))
        self.assertEqual(self.observe()["code"], 4)
        self.assertEqual(self.now, 8_000_000)
        self.events.append((self.now, META + packet(BASE)))
        self.assertEqual(self.observe()["code"], 4)
        self.assertEqual(self.now, 13_000_000)
        self.cancel = self.now + 1
        self.assertEqual(self.observe()["code"], 1)
        self.assertLessEqual(self.now, self.cancel + 200_000)
        self.assertEqual(self.closed, 3)

    def test_no_start_if_expiring_or_cancelled(self):
        self.phone_limit = 234_999_999
        self.assertEqual(self.observe()["code"], 2)
        self.cancel = 0
        self.assertEqual(self.observe()["code"], 1)
        self.assertEqual(self.opened, 0)

    def test_cleanup_failure_overrides_complete_observation(self):
        self.full_stream()
        self.cleanup_error = True
        result = self.observe()
        self.assertEqual(result["code"], 8)
        self.assertTrue(all(type(v) is int for v in result.values()))

    def test_only_confirmed_closed_failure_has_code_nine(self):
        for exc, code in ((video.VideoClosedError, 9), (OSError, 8)):
            with self.subTest(exc=exc), patch.object(video, "video_channel", side_effect=exc):
                self.assertEqual(self.observe()["code"], code)


class LiveVideoTests(VideoFixture, IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.feed = Queue()
        self.drained = Event()
        self.stop = Event()
        self.guard = SimpleNamespace(deadline=300., is_set=self.stop.is_set, ended=Event())
        self.phone = SimpleNamespace(deadline=325.)
        self.stats = dict(code=8, fresh=0, late=0, span_ms=0, pts_span_ms=0, gap_ms=0, lag_ms=0, first_ms=0)

    def recv(self, size):
        if not self.events:
            self.drained.set()
            try:
                self.events.append(self.feed.get(timeout=self.timeout / 1_000_000))
            except Empty:
                raise TimeoutError from None
        return super().recv(size)

    def live(self, warm=False):
        if warm:
            self.events.extend(((0, META + packet(BASE)), (400_000, packet(BASE + 400_000))))
        return video.live_video(self.phone, self.guard, self.stats)

    async def test_slow_consumer_gets_latest_on_one_channel_beyond_probe_limit(self):
        self.full_stream(213)
        async with self.live() as latest:
            self.assertIsInstance(latest, Latest)
            self.assertTrue(await asyncio.to_thread(self.drained.wait, 2))
            _, frame, at = await latest.get(0, 1)
            self.assertEqual((frame.pts, frame.time_base), (BASE + 212_000_000, Fraction(1, 1_000_000)))
            self.assertAlmostEqual(at, 212.1)
            self.assertEqual((self.opened, self.closed), (1, 0))
            self.assertFalse(self.guard.ended.is_set())
        self.assertEqual((self.opened, self.closed), (1, 1))
        self.assertTrue(self.guard.ended.is_set())
        self.assertEqual(self.stats, dict(code=0, fresh=213, late=0, span_ms=212000, pts_span_ms=212000,
                                          gap_ms=1000, lag_ms=0, first_ms=100))

    async def test_delayed_frame_keeps_pre_ack_capture_time(self):
        self.events.append((0, META + packet(BASE)))
        async with self.live() as latest:
            self.assertTrue(await asyncio.to_thread(self.drained.wait, 2))
            with self.assertRaises(asyncio.TimeoutError):
                await latest.get(0, .02)
            self.feed.put((400_000, packet(BASE + 400_000)))
            number, _, _ = await latest.get(0, 1)
            window = FrameWindow()
            window.reset(.6)
            image = np.zeros((1200, 540, 3), dtype=np.uint8)
            for received, pts, accepted in ((700_000, 500_000, False), (800_000, 800_000, True)):
                self.feed.put((received, packet(BASE + pts)))
                number, frame, at = await latest.get(number, 1)
                self.assertEqual(frame.pts, BASE + pts)
                self.assertAlmostEqual(at, pts / 1_000_000)
                self.assertEqual(window.push(image, at=at, received=received / 1_000_000, number=number,
                                             sequence=1, cue="play", pts=presentation(frame)), accepted)

    async def test_latest_expires_while_consumer_is_busy_and_recovers(self):
        async with self.live(warm=True) as latest:
            number, _, _ = await latest.get(0, 1)
            self.now = 720_000
            self.assertEqual((await latest.get(0, 1))[0], number)
            self.now = 720_001
            with self.assertRaises(asyncio.TimeoutError):
                await latest.get(0, .02)
            self.feed.put((800_000, packet(BASE + 800_000)))
            self.assertEqual((await latest.get(number, 1))[1].pts, BASE + 800_000)

    async def test_eof_invalidates_even_a_fresh_last_frame_and_never_reopens(self):
        async with self.live(warm=True) as latest:
            await latest.get(0, 1)
            self.feed.put((self.now, b""))
            self.assertTrue(await asyncio.to_thread(self.guard.ended.wait, 2))
            with self.assertRaises(VideoLost):
                await latest.get(0, 1)
        self.assertEqual((self.stats["code"], self.opened, self.closed), (3, 1, 1))

    async def test_stop_interrupts_idle_channel(self):
        async with self.live() as latest:
            self.stop.set()
            with self.assertRaises(VideoLost):
                await latest.get(0, 1)
        self.assertTrue(self.guard.ended.is_set())
        self.assertEqual((self.stats["code"], self.opened, self.closed), (1, 1, 1))

    async def test_absolute_guard_deadline_invalidates_a_fresh_frame(self):
        self.guard.deadline = .5
        async with self.live(warm=True) as latest:
            await latest.get(0, 1)
            self.now = 500_000
            with self.assertRaises(VideoLost):
                await latest.get(0, 1)
        self.assertEqual((self.stats["code"], self.opened, self.closed), (2, 1, 1))

    async def test_expired_guard_prevents_start(self):
        self.now = 300_000_000
        with self.assertRaises(VideoLost):
            async with self.live():
                self.fail("Expired guard opened a video channel")
        self.assertEqual((self.stats["code"], self.opened, self.closed), (2, 0, 0))

    async def test_unknown_cleanup_overrides_normal_exit(self):
        self.cleanup_error = True
        with self.assertRaises(RuntimeError) as failure:
            async with self.live(warm=True) as latest:
                await latest.get(0, 1)
        self.assertIs(type(failure.exception), RuntimeError)
        self.assertTrue(self.guard.ended.is_set())
        self.assertEqual((self.stats["code"], self.opened, self.closed), (8, 1, 1))
