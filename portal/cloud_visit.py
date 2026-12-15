"""Read-only inventory and activity discovery without Mac calibration files."""
import asyncio
from datetime import datetime, timezone
import time

import cv2 as cv

from drapo.discovery import candidate, listing, locked, snapshot
from drapo.registration import Unrecognized, extract_open, recognize, title
from drapo.stream import SessionGuard, require_foreground
from .cloud_vision import current, event_key, inspect, scene
from .game import active_tab, deck_data, deck_offset, header, sp_data, stamp
from .identity import Identity, NAME, tag
from .menus import Labels
from .sync import Visit


def live_markers(image):
    """Align repeated row controls against one another and the live scrollbar."""
    offset = deck_offset(image)
    if offset is None or active_tab(image) is None:
        return {}
    gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    positions = {}
    for slot in range(13):
        y = round((339 if slot == 0 else 536 + (slot - 1) * 131.65) - offset)
        if 325 <= y <= 952:
            positions[slot] = y
    best = {}
    for k, y in positions.items():
        button = gray[y+21:y+48, 398:478]
        if button.std() < 25:
            continue
        seen = {k: y}
        for other, top in positions.items():
            if other == k:
                continue
            band = gray[top+8:top+61, 394:482]
            _, score, _, (_, dy) = cv.minMaxLoc(cv.matchTemplate(band, button, cv.TM_CCOEFF_NORMED))
            if score >= .91 and 325 <= top + dy - 13 <= 952:
                seen[other] = top + dy - 13
        if len(seen) > len(best):
            best = seen
    return best if len(best) >= 2 else {}


class CloudVisit(Visit):
    async def __call__(self, phone, args, stop):
        self.guard = SessionGuard(stop, 820 if self.enrol is None else 1000)
        self.cancel, self.phone, self.args = stop, phone, args
        self.sequence = None
        self.deck, self.sp = [], None
        return await asyncio.to_thread(self.session)

    def capture(self):
        self.check()
        require_foreground(self.phone)
        frame = self.frame(self.sequence)
        self.sequence = frame.seq
        return frame

    def pair(self, menu, crops, reference):
        first = self.capture()
        self.pause(.15)
        second = self.capture()
        for frame in (first, second):
            if not current(frame.image, menu, crops, reference) or menu.owns and not self.identity.owns(frame.image):
                raise Unrecognized("角色或選單已變更，沒有繼續操作。")
            self.note(frame, menu.cue, (menu.action,))
        self.stable()
        return first, second

    def verify(self, screen, menu):
        if not menu or (menu.owns and not self.identity.owns(screen.image)):
            raise Unrecognized("角色或已選選單不符。")
        crops = menu.crops(screen.image)
        reference = scene(screen.image)
        self.pair(menu, crops, reference)
        self.check()
        require_foreground(self.phone)
        proof = inspect(self.memory, self.identity, menu, crops)
        self.check()
        # No model response can authorize a tap on a pre-response frame.
        self.window.reset(time.monotonic())
        first, last = self.pair(menu, crops, reference)
        if menu.action == "scroll":
            markers = live_markers(first.image)
            if not markers or markers != live_markers(last.image):
                raise Unrecognized("主卡組仍在移動，沒有捲動。")
        if self.memory.pending and self.memory.pending[0].action == "scroll":
            if not set(live_markers(last.image)).difference(self.seen_slots):
                self.memory.acknowledge(None)
                raise Unrecognized("捲動後沒有新的卡位，已停止。")
        self.memory.observe(menu.cue)
        return last, proof

    def move_verified(self, frame, menu):
        last, proof = self.verify(frame, menu)
        if menu.action == "scroll":
            action = dict(op="swipe", x=424, y=1984, x2=424, y2=1336, ms=1400)
        else:
            action = menu.tap(last)
        require_foreground(self.phone)
        self.check()
        self.stable()
        if time.monotonic() - last.captured > 6:
            raise Unrecognized("選單檢查逾時。")
        result = self.phone.act(action, frame=last)
        seq = result.get("seq") if isinstance(result, dict) else None
        if type(seq) != int or seq <= last.seq:
            raise Unrecognized("沒有收到手機操作確認，沒有重送。")
        self.sequence = seq
        self.memory.acknowledge(proof)
        self.window.reset(time.monotonic())
        self.pause(3.9)

    def screen(self):
        frame = self.capture()
        return frame, Labels(frame.image, recognize(frame.image))

    def wait_for_home(self):
        from django.db import connections
        from drapo.device import PACKAGE
        from .game_transfer import Transfer

        until = time.monotonic() + 600
        try:
            if self.phone.name != self.delivery.tenant.device or self.router.agent:
                raise Unrecognized("專屬裝置或引繼工作未能核對。")
            self.delivery.check()
            if self.prepare_play:
                self.prepare_play(self, until)
            else:
                # Never use the shared Play profile on a manually selected device.
                if not self.game_installed():
                    raise Unrecognized("手動指定的手機須先安裝日版遊戲。沒有提交任何登入資料。")
                self.pause(.7)
                self.phone.act(dict(op="open_app", package=PACKAGE))
                self.pause(2)
            Transfer(self, until).run()
        finally:
            # This phase runs in asyncio.to_thread, separate from the coordinator.
            connections.close_all()

    def bind(self):
        from .imports import matches_name

        self.pause(6)
        self.wait_for_home()
        self.update("正在核對遊戲首頁及角色名稱", phase="login")
        first, labels = self.screen()
        if not labels.home() or self.identity and not self.identity.owns(first.image):
            raise Unrecognized("請停在登記角色的遊戲首頁。")
        label = tag(first.image)
        try:
            identity = Identity(cv.imencode(".png", label)[1].tobytes())
        except ValueError:
            raise Unrecognized("沒有看清楚角色名稱。") from None
        second = self.capture()
        if (not identity.owns(second.image) or not all(
                matches_name(f.image, self.character) for f in (first, second))):
            raise Unrecognized("兩次角色名稱未能核對，沒有綁定。")
        self.identity = self.identity or identity
        self.confirm_home(first, labels)

    def confirm_home(self, frame, labels):
        menu = labels.navigation("home", "observe")
        confirmed, _ = self.verify(frame, menu)
        self.images = [confirmed.image]
        self.at = stamp()

    def reach_home(self):
        for _ in range(8):
            frame, labels = self.screen()
            if labels.home():
                self.confirm_home(frame, labels)
                return
            menu = labels.login()
            if menu:
                self.move_verified(frame, menu)
            else:
                self.pause(2)
        raise Unrecognized("未能核對角色首頁，請手動完成更新或登入。")

    def inventory(self):
        self.update("正在讀取主卡組和 SP", phase="inventory")
        self.seen_slots = set()
        for _ in range(16):
            frame, labels = self.screen()
            cue = labels.inventory()
            if cue == "home" and self.sp is not None:
                self.confirm_home(frame, labels)
                return
            if cue == "home":
                action = "cards"
            elif cue == "cards":
                action = "sp" if 12 in self.seen_slots else "deck"
            elif cue == "deck":
                slots = set(live_markers(frame.image))
                if not slots - self.seen_slots:
                    raise Unrecognized("沒有看清新的主卡位置，已停止捲動。")
                action = "home" if 12 in slots else "scroll"
            elif cue == "sp":
                action = "home"
            else:
                raise Unrecognized("未能核對卡組頁。")
            menu = labels.navigation(cue, action)
            self.move_verified(frame, menu)
            if cue == "deck":
                self.seen_slots.update(slots)
                self.deck.append(frame.image)
            elif cue == "sp":
                self.sp = frame.image
        raise Unrecognized("卡組讀取未完成。")

    def scan(self):
        self.update("正在核對活動清單", phase="inventory")
        results, events, attempted = [], {}, set()
        for _ in range(4):
            home, labels = self.screen()
            self.move_verified(home, labels.navigation("home", "special"))
            first, banner = self.screen()
            if not self.identity.owns(first.image):
                raise Unrecognized("無法核對活動所屬角色。")
            now = datetime.now(timezone.utc)
            items = listing(banner.clear, now)
            if not items:
                raise Unrecognized("未發現可核對的活動日期。")
            if not results:
                results = items
            item = next((i for i in items if candidate(items, i) and
                         (i["title"], i["until"]) not in attempted), None)
            if not item:
                break
            jp, until = item["title"], item["until"]
            attempted.add((jp, until))
            context = jp + until
            entry = banner.event(jp, until, context)
            if not entry or entry.cue != "event_list":
                break
            self.move_verified(first, entry)
            second, detail = self.screen()
            link = detail.event(jp, until, context)
            if not link or link.cue != "collab":
                break
            self.move_verified(second, link)
            third, levels = self.screen()
            images = [first.image, second.image, third.image]
            rows = [banner.clear, detail.clear, levels.clear]
            if not all(self.identity.owns(im) for im in images):
                raise Unrecognized("活動清單與角色不符。")
            found = {}
            for row in levels.clear:
                match = title(row)
                if not match or match[0] != jp:
                    continue
                try:
                    data, _ = extract_open(images, rows, now, NAME, *match)
                except Unrecognized:
                    continue
                if data["until"] == until:
                    data.pop("regions")
                    found[event_key(data)] = data
            # A discovery visit may return home, never select a tier or confirm departure.
            self.move_verified(third, levels.navigation("difficulty", "home", jp))
            events.update(found)
            for entry in results:
                if (entry["title"], entry["until"]) == (jp, until):
                    entry.update(levels=list(found), locked=locked(levels.clear),
                                 status="ready" if found else "unverified")
            self.activities = {**snapshot(results), "events": events.copy()}
        if results and not self.activities:
            # No verified tier. Keep existing data rather than inventing a playable route.
            raise Unrecognized("活動清單沒有已核對難度。")

    def session(self):
        if self.enrol is not None:
            self.bind()
        else:
            self.login()
        if not self.events_only:
            try:
                self.inventory()
            except Unrecognized:
                self.check()
                self.incomplete = True
                self.update("主頁已確認，部分裝備未核對，保留上次裝備資料。", tone="warn")
                return 1
        try:
            self.scan()
        except Unrecognized:
            self.check()
            self.update("未能完整核對活動，保留已確認的項目。", tone="warn")
        return 1

    def read(self):
        if not self.images:
            raise Unrecognized("未確認角色首頁。")
        result = header(self.images[0], True)
        if self.deck and self.sp is not None and not self.incomplete:
            try:
                deck = deck_data(self.deck, locate=live_markers)
                sp = sp_data(self.sp, live=True)
                for item in deck["slots"]:
                    item.pop("thumb", None)
                result.update(deck=deck, sp=sp)
            except Unrecognized:
                self.incomplete = True
        if not result:
            raise Unrecognized("首頁未讀出資料。")
        return result
