"""One Jev observation per proposal. A second, local ADB capture can only veto it."""

import re
from time import monotonic

import cv2 as cv
import numpy as np

from .adb_runtime import SUPPORTED_SIZES
from .device import Frame, PACKAGE
from .registration import Unrecognized


def _gesture(frame, box, gesture):
    # Bound the size of a single button/card or a scrollable viewport, never its location.
    edges = tuple(getattr(box, k, None) for k in ("left", "top", "right", "bottom"))
    if any(type(n) not in (int, float) or not 0 <= n <= 1 for n in edges):
        raise Unrecognized("Jev 目標超出畫面。")
    left, top, right, bottom = edges
    w, h = right - left, bottom - top
    x = round((left + right) * frame.width / 2)
    y = round((top + bottom) * frame.height / 2)
    if gesture == "tap" and .03 <= w <= .98 and .01 <= h <= .25:
        return dict(op="tap", x=x, y=y)
    if gesture == "scroll" and .20 <= w and .22 <= h <= .95:
        y = round((bottom - h * .15) * frame.height)
        y2 = round((top + h * .15) * frame.height)
        return dict(op="swipe", x=x, y=y, x2=x, y2=y2, ms=375)
    if gesture == "play" and .06 <= w <= .32 and .04 <= h <= .25:
        # Match the existing hand swipe travel, relative to the detected card centre.
        y2 = y - round(.15 * frame.height)
        if y2 > 0:
            return dict(op="swipe", x=x, y=y, x2=x, y2=y2, ms=165)
    raise Unrecognized("Jev 手勢或目標大小不符。")


def _still(before, after, box):
    """Allow small animations elsewhere, veto changed buttons and large overlays."""
    diff = cv.absdiff(before, after)
    if diff.mean() >= 12 or (diff > 36).mean() >= .10:
        return False
    if box is None:
        return True
    h, w = before.shape[:2]
    roi = np.s_[round(h * box.top):round(h * box.bottom), round(w * box.left):round(w * box.right)]
    target = diff[roi]
    return (cv.meanStdDev(after[roi])[1].max() >= 4
            and target.mean() < 9 and (target > 36).mean() < .06)


class _Expired(Exception):
    """The final ADB checks ran out the clock before any gesture was sent."""


class Screen:
    """Only the most recent full-screen observation can authorize one proposal."""

    def __init__(self, phone, stop, deadline, *, check_frame=None):
        self.phone, self.stop, self.deadline = phone, stop, deadline
        self.check_frame = check_frame
        self._seq = self._shape = self._pending = None
        self._uncertain = False

    def _check(self):
        now = monotonic()
        if self._uncertain or self.stop.is_set() or not now < self.deadline:
            raise Unrecognized("已停止或超出操作時限。")
        return now

    def _observe(self):
        start = self._check()
        try:
            frame = self.phone.observe()
        except Exception:
            raise Unrecognized("未能取得遊戲畫面，已停止。") from None
        received = self._check()
        if (not isinstance(frame, Frame) or frame.package != PACKAGE
                or type(frame.seq) is not int or frame.seq <= 0
                or self._seq is not None and frame.seq != self._seq + 1
                or type(frame.width) is not int or type(frame.height) is not int
                or (frame.width, frame.height) != (1080, 2400)
                or not isinstance(frame.image, np.ndarray) or frame.image.dtype != np.uint8
                or frame.image.shape[2:] != (3,) or frame.image.shape[:2][::-1] not in SUPPORTED_SIZES
                or self._shape is not None and frame.image.shape != self._shape):
            raise Unrecognized("遊戲、畫面尺寸或控制序號已變更，已停止。")
        frame.captured, frame.received = start, received
        self._seq, self._shape = frame.seq, frame.image.shape
        if self.check_frame is not None:
            self.check_frame(frame)
            self._check()
        return frame

    def _check_editor(self):
        # Never log the input method's editor details.
        try:
            self.phone.check_game()
            states = re.findall(rb"\bmInputShown=(\S+)", self.phone.cmd("shell", "dumpsys", "input_method"))
        except Exception:
            raise Unrecognized("未能核對遊戲前景或鍵盤狀態，沒有傳送畫面。") from None
        if not states or any(state != b"false" for state in states):
            raise Unrecognized("未能確認鍵盤已關閉，沒有傳送畫面。")
        self._check()

    def capture(self):
        self._pending = None
        frame = self._observe()
        # Android.observe checks focus before screencap. Recheck after it.
        self._check_editor()
        self._pending = frame
        return self._pending

    def confirm_return(self, frame):
        """An unacknowledged or stale final observation never credits the round."""
        if frame is not self._pending:
            return False
        self._pending = None
        fresh = self._observe()
        return self._check() - frame.captured <= 10 and _still(frame.image, fresh.image, None)

    def execute(self, frame, box, gesture, *, check_editor=False):
        """Return False only when a fresh proposal is needed and nothing was sent."""
        if frame is None or frame is not self._pending or frame.seq != self._seq:
            raise Unrecognized("畫面已被取代或已經使用。")
        self._pending = None
        action = _gesture(frame, box, gesture)
        # Both budgets include the ADB round trip. Card turns expire faster than menus.
        total, latest = (3.6, 1.25) if gesture == "play" else (10, 5)
        if not 0 <= self._check() - frame.captured <= total:
            return False
        fresh = self._observe()
        if not _still(frame.image, fresh.image, box):
            return False
        if check_editor:
            self._check_editor()
        else:
            try:
                self.phone.check_game()
            except Exception:
                raise Unrecognized("未確認遊戲仍在前景，已停止。") from None
        expires = min(frame.captured + total, fresh.captured + latest)
        if self._check() > expires:
            return False

        def before_input():
            # Android.act has now finished its final device and foreground round trips.
            if self._check() > expires:
                raise _Expired
            self._uncertain = True

        try:
            reply = self.phone.act(action, frame=fresh, before_input=before_input)
        except _Expired:
            return False
        except Unrecognized:
            raise
        except Exception:
            self._uncertain = True
            raise Unrecognized("手機操作結果不明，已停止，沒有重送。") from None
        seq = reply.get("seq") if isinstance(reply, dict) else None
        if not self._uncertain or type(seq) is not int or seq != self._seq + 1:
            self._uncertain = True
            raise Unrecognized("手機未確認操作，已停止，沒有重送。")
        self._seq, self._uncertain = seq, False
        return True
