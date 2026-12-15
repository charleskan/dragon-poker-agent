"""Bounded observation of the currently visible special-dungeon menus."""

from dataclasses import dataclass
from datetime import datetime, timezone
import time

import cv2 as cv

from drapo.discovery import candidate, compile_menu, entry_point, listing, snapshot
from drapo.registration import Unrecognized, recognize, title
from drapo.route import known_route
from drapo.stream import require_foreground
from .game import page
from .identity import NAME
from .sync import locate


@dataclass
class Screen:
    frame: object
    cue: str
    rows: list
    entries: list
    action: dict | None = None


class Scout:
    """A scan can open a banner and its menu, never a level or a confirmation."""

    def __init__(self, visit):
        self.v = visit
        self.base = known_route("private/pve", "local")
        self.listing = None
        self.info = None
        self.target = None
        self.attempted = set()
        self.items = []
        self.start = time.monotonic()

    def detect(self, f):
        im = f.image
        identity = self.v.identity
        if not identity.owns(im):
            return Screen(f, "unknown", [], [])
        cue = page(im, identity)
        if cue:
            return Screen(f, cue, [], [])
        rows = recognize(im)
        if self.target:
            name = self.target["title"]
            if any(
                title(r) and title(r)[0] == name and 270 <= r["x"] <= 291 and 260 <= r["y"] <= 953
                for r in rows
            ):
                return Screen(f, "difficulty", rows, [])
            try:
                x, y = entry_point(im, rows, name)
            except Unrecognized:
                return Screen(f, "unknown", rows, [])
            else:
                return Screen(f, "collab", rows, [], dict(op="tap", x=2 * x, y=2 * y))
        items = listing(rows, datetime.now(timezone.utc))
        if items:
            locate(im, "home")
            return Screen(f, "event_list", rows, items)
        return Screen(f, "unknown", rows, [])

    @staticmethod
    def key(item):
        return item["title"], item["until"]

    def choose(self, screen):
        im = screen.frame.image
        if screen.cue == "home":
            return locate(im, "special")
        if screen.cue in ("deck", "sp", "difficulty"):
            return locate(im, "home")
        if screen.cue == "event_list" and self.target:
            matches = [i for i in screen.entries if self.key(i) == self.key(self.target)]
            if len(matches) == 1 and candidate(screen.entries, matches[0]):
                # Tap within the dated banner, never the points row or shop.
                y = matches[0]["y"] - 96
                if 180 <= y <= 920:
                    return dict(op="tap", x=540, y=y * 2)
        if screen.cue == "collab":
            return screen.action
        raise Unrecognized("這個選單沒有可核對的活動入口。")

    def capture(self, after):
        v = self.v
        for _ in range(6):
            f = v.frame(after)
            screen = self.detect(f)
            after = f.seq
            v.note(f, screen.cue)
            if screen.cue != "unknown":
                return screen
            if v.router:
                plan, after = v.recover_menu(f, known=lambda item: self.detect(item).cue != "unknown")
                if plan == "stop":
                    break
            v.pause(1.2)
        raise Unrecognized("活動頁暫時無法辨認。")

    def pair(self, first):
        v = self.v
        epoch = v.window.epoch
        v.pause(0.25)
        last = self.capture(first.frame.seq)
        if v.router and v.window.epoch != epoch:
            if last.cue != first.cue:
                raise Unrecognized("活動頁已切換，沒有重用先前的操作。")
            first = last
            v.pause(0.25)
            last = self.capture(first.frame.seq)
        if last.cue != first.cue:
            raise Unrecognized("活動選單正在切換，已停止操作。")
        if first.cue == "event_list" and first.entries != last.entries:
            raise Unrecognized("活動清單出現變動，未選擇橫幅。")
        if first.cue == "difficulty":
            a, b = [s.frame.image[260:955, 272:538] for s in (first, last)]
            if cv.absdiff(a, b).mean() > 6:
                raise Unrecognized("活動難度仍在載入。")
        v.stable()
        return first, last

    def tap(self, first, last):
        v = self.v
        action = self.choose(first)
        if self.choose(last) != action:
            raise Unrecognized("活動入口位置已變更。")
        require_foreground(v.phone)
        v.check()
        v.stable()
        ack = v.phone.act(action, frame=last.frame)
        if type(ack.get("seq")) != int or ack["seq"] <= last.frame.seq:
            raise Unrecognized("未能確認操作，沒有重送。")
        v.window.reset(time.monotonic())
        v.pause(3.5)
        return self.capture(ack["seq"])

    def next_item(self):
        return next(
            (i for i in self.items if candidate(self.items, i) and self.key(i) not in self.attempted),
            None,
        )

    def retain(self):
        self.v.activities = snapshot(self.items)

    def run(self, frame):
        v = self.v
        v.update("正在核對活動清單及可選難度，掃描期間不會選關", phase="discover")
        current = self.detect(frame)
        previous = None
        for _ in range(17):
            if time.monotonic() - self.start > 145:
                raise Unrecognized("已達活動掃描時限。")
            current, last = self.pair(current)
            cue = last.cue
            if cue == previous:
                raise Unrecognized("活動頁沒有切換，沒有重複操作。")
            if cue == "event_list":
                if not self.items:
                    self.items = last.entries
                    v.update(f"在清單看到 {len(self.items)} 個活動", phase="discover")
                    self.retain()
                self.target = self.next_item()
                if not self.target or len(self.attempted) >= 3:
                    break
                self.listing = last
                self.info = None
                self.attempted.add(self.key(self.target))
            elif cue == "collab":
                self.info = last
            elif cue == "difficulty":
                if not self.target or self.info is None or not self.listing:
                    raise Unrecognized("缺少活動來源，未登記難度。")
                group = (self.listing, self.info, last)
                updated = compile_menu(
                    self.target,
                    [s.frame.image for s in group],
                    [s.rows for s in group],
                    identity=v.identity,
                    base=self.base,
                    folder=v.folder,
                    now=datetime.now(timezone.utc),
                    role_box=NAME,
                )
                self.items[self.items.index(self.target)] = updated
                self.retain()
                v.update(f"已核對 {len(updated['levels'])} 個可用難度", phase="discover")
                self.target = None
                if not self.next_item() or len(self.attempted) >= 3:
                    break
            elif cue not in ("home", "deck", "sp"):
                raise Unrecognized("沒有可核對的活動按鈕。")
            previous = cue
            current = self.tap(current, last)
        if not v.activities:
            raise Unrecognized("未能確認活動清單。")
