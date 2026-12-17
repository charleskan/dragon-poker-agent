"""Local Android transport, pinned to a pre-authorized serial and Android ID.

The sequence is per process. ADB has no remote conditional-input primitive,
so the handset must be dedicated to this worker for the duration of a job.
"""

import asyncio
from contextlib import asynccontextmanager
import re
from threading import Lock
import time

from .device import Adb, Frame, PACKAGE, decode


SUPPORTED_SIZES = ((1080, 2400), (720, 1600), (540, 1200))


class Android(Adb):
    transport = "adb"

    def __init__(self, serial, android_id):
        super().__init__(serial)
        self.android_id = android_id
        self.sequence = 0
        self.lock = Lock()
        self.size = (1080, 2400)

    def pin(self):
        result = self.cmd("shell", "settings", "get", "secure", "android_id").strip().decode("ascii")
        if not self.android_id or result != self.android_id:
            raise RuntimeError("Wrong device")

    def ready(self):
        self.pin()
        sizes = re.findall(rb"(\d+)x(\d+)", self.cmd("shell", "wm", "size"))
        size = tuple(map(int, sizes[-1])) if sizes else None
        if size not in SUPPORTED_SIZES:
            raise RuntimeError("Wrong device geometry")
        self.size = size
        if (
            b"package:" + PACKAGE.encode()
            not in self.cmd("shell", "pm", "list", "packages", PACKAGE).splitlines()
        ):
            raise RuntimeError("Install Dragon Poker in Google Play")

    def foreground(self):
        window = self.cmd("shell", "dumpsys", "window").decode(errors="replace")
        match = re.search(r"mCurrentFocus=[^\n]*?\s([\w.]+)/", window)
        return match[1] if match else ""

    def check_game(self):
        self.pin()
        if self.foreground() != PACKAGE:
            raise RuntimeError("Dragon Poker left the foreground")

    def image(self):
        data = decode(self.cmd("exec-out", "screencap", "-p"))
        if data.shape[:2] != self.size[::-1]:
            raise RuntimeError("Device geometry changed")
        return data

    def observe(self):
        with self.lock:
            self.check_game()
            im = self.image()
            self.sequence += 1
            return Frame(im, PACKAGE, 1080, 2400, self.sequence)

    def act(self, action, *, frame=None, before_input=None):
        with self.lock:
            self.pin()
            if action.get("op") == "open_app" and action.get("package") == PACKAGE:
                super().act(action)
            else:
                if (
                    frame is None
                    or frame.package != PACKAGE
                    or type(frame.seq) != int
                    or frame.seq != self.sequence
                    or self.sequence <= 0
                ):
                    raise RuntimeError("Outdated game observation")
                for key, limit in (("x", 1080), ("y", 2400), ("x2", 1080), ("y2", 2400), ("ms", 2001)):
                    if key in action and (type(action[key]) != int or not 0 <= action[key] < limit):
                        raise ValueError("Input outside screen")

                def commit():
                    # Consume the frame only after the last foreground and freshness checks.
                    if before_input is not None:
                        before_input()
                    self.sequence += 1

                scale = self.size[0] / 1080
                super().act(
                    {k: int(v * scale) if k in ("x", "x2", "y", "y2") else v for k, v in action.items()},
                    before_input=commit,
                )
                return {"seq": self.sequence}
            self.sequence += 1
            return {"seq": self.sequence}

    def close_game(self):
        self.check_game()
        self.cmd("shell", "am", "force-stop", PACKAGE)
        self.sequence += 1

    @asynccontextmanager
    async def video(self):
        yield Screens(self)


class Screens:
    """Capture on demand with no playout queue. Age includes ADB round trip."""

    def __init__(self, device):
        from av import VideoFrame

        self.make_frame = VideoFrame.from_ndarray
        self.device = device
        self.number = 0
        self.dropped = 0

    def capture(self):
        return self.make_frame(self.device.image(), format="bgr24")

    async def get(self, previous, timeout=5.0):
        end = time.monotonic() + timeout
        for _ in range(3):
            at = time.monotonic()
            if end <= at:
                break
            video = await asyncio.wait_for(asyncio.to_thread(self.capture), end - at)
            self.number += 1
            if time.monotonic() - at <= 0.32:
                return self.number, video, at
            self.dropped += 1
        from .stream import VideoLost

        raise VideoLost("ADB capture stalled")
