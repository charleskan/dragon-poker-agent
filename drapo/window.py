from collections import deque
from dataclasses import dataclass, field
from math import isfinite
import cv2 as cv


def menu_pixels(image):
    return cv.resize(image, (108, 240), interpolation=cv.INTER_AREA)[20:213].copy()


def black_playfield(pixels):
    return pixels.shape == (193, 108, 3) and not pixels[24:-4].any()


@dataclass(frozen=True)
class TimestampedFrame:
    at: float
    received: float
    number: int
    sequence: int
    epoch: int
    cue: str
    key: tuple
    pixels: object = field(repr=False, compare=False)
    pts: float | None = None


class FrameWindow:

    def __init__(self, *, seconds=1.35, capacity=16, max_age=0.35, gap=0.52):
        self.seconds = seconds
        self.max_age = max_age
        self.gap = gap
        self.items = deque(maxlen=capacity)
        self.epoch = 0
        self.fence = float("-inf")
        self.last_number = -1
        self.last_sequence = -1
        self.last_at = float("-inf")
        self.last_pts = None
        self.dropped = 0

    @classmethod
    def menu(cls, *, max_age=10):
        return cls(seconds=2 * max_age, capacity=10, max_age=max_age, gap=max_age)

    def reset(self, at=None, *, reconnect=False):
        self.epoch += 1
        self.items.clear()
        if at is not None:
            self.fence = max(self.fence, at)
        if reconnect:
            self.last_pts = None
            self.last_number = -1

    def push(self, image, *, at, received, number, sequence, cue, key=(), pts=None):
        if (
            type(number) != int
            or type(sequence) != int
            or min(number, sequence) < 0
            or not isfinite(at)
            or not isfinite(received)
            or at < self.fence
            or at < self.last_at
            or number <= self.last_number
            or received < at
            or sequence < self.last_sequence
            or received - at > self.max_age
            or (
                pts is not None
                and (not isfinite(pts) or self.last_pts is not None and pts <= self.last_pts)
            )
        ):
            self.dropped += 1
            return False
        if at - self.last_at > self.gap:
            self.reset()
        self.last_number, self.last_at = number, at
        self.last_sequence = sequence
        if pts is not None:
            self.last_pts = pts
        while self.items and self.items[0].at < received - self.seconds:
            self.items.popleft()
        pixels = menu_pixels(image)
        pixels.setflags(write=False)
        self.items.append(
            TimestampedFrame(at, received, number, sequence, self.epoch, cue, tuple(key), pixels, pts)
        )
        return True

    def tail(self):
        if not self.items:
            return []
        end = self.items[-1]
        tail = []
        for item in reversed(self.items):
            if (item.cue, item.key) != (end.cue, end.key):
                break
            tail.append(item)
        return tail

    def stable(self, now, *, minimum=2, span=0.055):
        tail = self.tail()
        return bool(
            len(tail) >= minimum
            and 0 <= now - tail[0].at <= self.max_age
            and now - tail[minimum - 1].at <= self.seconds
            and tail[0].at - tail[-1].at >= span
            and tail[0].cue != "unknown"
        )

    def trace_facts(self):
        facts = self.facts()
        if self.items:
            end = self.items[-1]
            facts["tail"] = [
                {
                    "number": item.number,
                    "sequence": item.sequence,
                    "cue": item.cue,
                    "offsetMs": round((item.at - end.at) * 1000),
                    "decodeMs": round((item.received - item.at) * 1000),
                    "pts": item.pts,
                }
                for item in list(self.items)[-4:]
            ]
        return facts

    def facts(self):
        tail = self.tail()
        if not tail:
            return {"frames": 0, "span": 0, "motion": "new"}
        motion = "new"
        if len(self.items) > 1:
            delta = cv.absdiff(self.items[-1].pixels, self.items[-2].pixels).mean()
            motion = "moving" if delta > 5 else "steady"
        return {
            "frames": len(tail),
            "span": round(1000 * (tail[0].at - tail[-1].at)),
            "motion": motion,
            "epoch": self.epoch,
            "dropped": self.dropped,
        }
