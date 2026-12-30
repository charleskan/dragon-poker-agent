import asyncio
from contextlib import asynccontextmanager
from fractions import Fraction
import math
import struct
import threading
import time

import av

from drapo.stream import Latest, VideoLost
from scripts.vmos_clipboard import VideoClosedError, video_channel


_CONFIG = 1 << 63
_PTS = (1 << 62) - 1
_SECOND = 1_000_000
_AGE = 320000


class _End(Exception):
    pass


def _now():
    return time.monotonic_ns() // 1000


def _receive(channel, stop, limit, result, source=None):
    start = _now()
    end = start + 210 * _SECOND if source is None else limit
    if end > limit:
        return 2
    live = start + 8 * _SECOND

    def check():
        stopped = stop.is_set()
        now = _now()
        if source is not None and now >= end:
            raise _End(2)
        if stopped:
            raise _End(1)
        if now >= live and live <= end:
            raise _End(4)
        if source is not None and source.closing.is_set():
            raise _End(0 if source.number else 4)
        if now >= end:
            raise _End(0 if min(result["span_ms"], result["pts_span_ms"]) > 180000 else 4)
        return now

    def read(size):
        data = bytearray()
        while len(data) < size:
            channel.settimeout(min(.2, (min(end, live) - check()) / _SECOND))
            try:
                chunk = channel.recv(min(65536, size - len(data)))
            except TimeoutError:
                continue
            if not chunk:
                raise _End(3)
            if not data:
                at = _now()
                check()
            data.extend(chunk)
        return at, data

    try:
        if struct.unpack(">4sII", read(12)[1]) != (b"h264", 720, 1600):
            return 5
        decoder = av.CodecContext.create("h264", "r")
        decoder.thread_count = 1
        config = bytearray()
        pending = {}
        previous = origin = first = last = warm = None
        while True:
            arrival, header = read(12)
            flags, size = struct.unpack(">QI", header)
            if not 0 < size <= 4 * 1024**2:
                return 5
            if flags & _CONFIG:
                if flags != _CONFIG or len(config) + size > 1024**2:
                    return 5
                config.extend(read(size)[1])
                continue
            pts = flags & _PTS
            if previous is not None and pts <= previous:
                return 6
            previous = pts
            if len(pending) >= 32:
                return 7
            pending[pts] = arrival
            payload = read(size)[1]
            check()
            packet = av.Packet(config + payload if config else payload)
            config = bytearray()
            packet.pts = pts
            packet.time_base = Fraction(1, _SECOND)
            for frame in decoder.decode(packet):
                now = check()
                if (frame.width, frame.height) != (720, 1600):
                    return 5
                if frame.is_corrupt:
                    return 7
                if not pending or frame.pts != next(iter(pending)):
                    return 6
                stamp = frame.pts
                at = pending.pop(stamp)
                if first is not None and stamp - first[1] > at - first[0] + 5 * _SECOND:
                    return 6
                offset = at - stamp
                origin = min(origin, offset) if origin is not None else offset
                lag = now - origin - stamp
                result["lag_ms"] = max(result["lag_ms"], (lag + 999) // 1000)
                if lag > _AGE:
                    result["late"] += 1
                    continue
                if first is None:
                    first = (at, stamp)
                    result["first_ms"] = (now - start + 999) // 1000
                else:
                    result["gap_ms"] = max(result["gap_ms"], (at - last + 999) // 1000)
                result["fresh"] += 1
                result["span_ms"] = (at - first[0]) // 1000
                result["pts_span_ms"] = (stamp - first[1]) // 1000
                last = at
                live = at + 5 * _SECOND
                if source is not None:
                    if getattr(frame, "time_base", None) not in (None, packet.time_base):
                        return 6
                    frame.time_base = packet.time_base
                    if warm is None or warm[0] - warm[1] - origin > _AGE:
                        warm = at, stamp
                    if min(at - warm[0], stamp - warm[1]) >= _AGE:
                        source.offer(frame, origin + stamp)
    except _End as done:
        return done.args[0]
    except (av.FFmpegError, ValueError, OverflowError):
        return 7
    except OSError:
        return 3


class _LiveLatest(Latest):
    def __init__(self, guard):
        super().__init__()
        self.guard = guard
        self.loop = asyncio.get_running_loop()
        self.closing = threading.Event()
        self.lock = threading.Lock()
        self.queued = None

    def stopped(self):
        return (self.closing.is_set() or self.guard.ended.is_set() or self.guard.is_set()
                or _now() >= self.guard.deadline * _SECOND)

    def offer(self, frame, captured):
        with self.lock:
            if self.queued is None:
                self.loop.call_soon_threadsafe(self.deliver)
            else:
                self.dropped += 1
            self.queued = frame, captured

    def deliver(self):
        with self.lock:
            frame, captured = self.queued
            self.queued = None
        if self.stopped() or not 0 <= _now() - captured <= _AGE:
            self.dropped += 1
            return
        self.put(frame, captured / _SECOND)

    async def get(self, previous, timeout=5.):
        async with asyncio.timeout(timeout):
            while not self.error and not self.stopped():
                if self.number > previous:
                    frame, at = self.last
                    if 0 <= _now() - round(at * _SECOND) <= _AGE:
                        return self.number, frame, at
                self.event.clear()
                await self.event.wait()
        raise VideoLost("Video ended")


@asynccontextmanager
async def live_video(phone, guard, stats):
    latest = _LiveLatest(guard)
    ready = asyncio.Event()
    code = 8

    def drain():
        nonlocal code
        try:
            if (type(guard.deadline) not in (int, float) or not math.isfinite(guard.deadline)
                    or _now() >= guard.deadline * _SECOND):
                code = 2
                return
            if latest.stopped():
                code = 1
                return
            with video_channel(phone) as channel:
                latest.loop.call_soon_threadsafe(ready.set)
                try:
                    status = _receive(channel, guard, int(guard.deadline * _SECOND), stats, latest)
                except Exception:
                    status = 7
                finally:
                    guard.ended.set()
                    latest.loop.call_soon_threadsafe(latest.close)
            code = status
        except VideoClosedError:
            code = 9
        except Exception:
            code = 8
        finally:
            guard.ended.set()
            latest.loop.call_soon_threadsafe(ready.set)

    thread = threading.Thread(target=drain, name="v08-live-video", daemon=True)
    thread.start()
    try:
        await ready.wait()
        if latest.stopped():
            raise VideoLost("Video unavailable")
        yield latest
    finally:
        latest.closing.set()
        await asyncio.to_thread(thread.join, 25 if ready.is_set() else 78)
        latest.last = None
        stats["code"] = 8 if thread.is_alive() else code
        if stats["code"] == 8:
            raise RuntimeError("Video cleanup unconfirmed")


def observe_video(phone, stop):
    result = dict(code=8, fresh=0, late=0, span_ms=0, pts_span_ms=0, gap_ms=0, lag_ms=0, first_ms=0)
    deadline = getattr(phone, "deadline", None)
    if stop.is_set():
        result["code"] = 1
    elif type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline * _SECOND - _now() < 235 * _SECOND:
        result["code"] = 2
    else:
        try:
            with video_channel(phone) as channel:
                try:
                    code = _receive(channel, stop, int(deadline * _SECOND) - 25 * _SECOND, result)
                except Exception:
                    code = 7
            if code == 0 and stop.is_set():
                code = 1
            if code == 0 and _now() >= deadline * _SECOND:
                code = 2
            result["code"] = code
        except VideoClosedError:
            result["code"] = 9
        except Exception:
            result["code"] = 8
    return result
