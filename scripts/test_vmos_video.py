from collections import deque
from contextlib import contextmanager
from fractions import Fraction
import struct
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from scripts import vmos_video as video


META = struct.pack(">4sII", b"h264", 720, 1600)
BASE = 1 << 40


def packet(flags, data=b"frame"):
    return struct.pack(">QI", flags, len(data)) + data


class VideoTests(TestCase):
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

    def full_stream(self):
        self.events.append((0, META + packet(1 << 63, b"S") + packet(1 << 63, b"P")))
        for i in range(210):
            key = 1 << 62 if i == 0 else 0
            self.events.append((100_000 + i * 1_000_000, packet(key | (BASE + i * 1_000_000))))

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
