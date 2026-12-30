from fractions import Fraction
import math
import struct
import time

import av

from scripts.vmos_clipboard import VideoClosedError, video_channel


_CONFIG = 1 << 63
_PTS = (1 << 62) - 1
_SECOND = 1_000_000


class _End(Exception):
    pass


def _now():
    return time.monotonic_ns() // 1000


def _receive(channel, stop, limit, result):
    start = _now()
    end = start + 210 * _SECOND
    if end > limit:
        return 2
    live = start + 8 * _SECOND

    def check():
        if stop.is_set():
            raise _End(1)
        now = _now()
        if now >= live and live <= end:
            raise _End(4)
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
        previous = origin = first = last = None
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
                if lag > 320000:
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
    except _End as done:
        return done.args[0]
    except (av.FFmpegError, ValueError, OverflowError):
        return 7
    except OSError:
        return 3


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
