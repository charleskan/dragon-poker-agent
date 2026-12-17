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
from .menus import Labels, UnsafeMenu
from .sync import Visit


class _NoEventLink(Unrecognized):
    """An event entry could not be located on the current screen."""


def _event_link(labels, jp, until, cue):
    menu = labels.event(jp, until, jp + until)
    if not menu or menu.cue != cue:
        raise _NoEventLink("活動清單沒有已核對難度。")
    return menu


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
    last_action = None
    tier_offset = 0
    _menu_frame = None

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
            if menu.owns and not self.identity.owns(frame.image):
                raise UnsafeMenu("無法核對選單所屬角色，已停止操作。")
            if not current(frame.image, menu, crops, reference):
                raise Unrecognized("選單已變更，沒有繼續操作。")
            self.note(frame, menu.cue, (menu.action,))
        self.stable()
        return first, second

    def verify(self, screen, menu):
        if not menu:
            raise Unrecognized("未能核對所選選單。")
        if menu.owns and not self.identity.owns(screen.image):
            raise UnsafeMenu("無法核對選單所屬角色，已停止操作。")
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
            raise UnsafeMenu("沒有收到手機操作確認，沒有重送。")
        self.sequence = seq
        self.last_action = menu.action
        self.memory.acknowledge(proof)
        self.window.reset(time.monotonic())
        self.pause(3.9)

    def screen(self):
        frame = self.capture()
        return frame, Labels(frame.image, recognize(frame.image))

    def note_menu_frame(self, frame, labels, cue):
        """Hold only the latest owned event menu until the next observation or input."""
        if not getattr(getattr(self, "runner", None), "screen_log", None):
            return
        self._menu_frame = None
        if cue not in ("event_list", "collab", "difficulty") or not self.identity:
            return
        from .vmos_visit import VmosLabels
        if isinstance(labels, VmosLabels) and labels.image is frame.image:
            self._menu_frame = frame, labels, cue

    def _scan_failure(self, reason, *, protected=False):
        log = getattr(getattr(self, "runner", None), "screen_log", None)
        latest, self._menu_frame = self._menu_frame, None
        if log is None:
            return
        stage = getattr(self, "scan_stage", "events")
        image = None
        if latest and not protected and (stage == latest[2] or stage == "return_home"):
            frame, labels, _ = latest
            if frame.seq == self.sequence:
                image = self._menu_preview(frame, labels)
        log.failure(stage, reason, image=image)

    def _menu_preview(self, frame, labels):
        # Reuse the local label inspection. A visible public menu, no keyboard,
        # and no transfer/account prompts are prerequisites for a diagnostic.
        import re
        from drapo.device import PACKAGE
        from .transfer_screen import CONTEXT, DENIED, UNSAFE
        from .vmos_visit import _event_footer
        try:
            if (frame.package != PACKAGE or not self.identity.owns(frame.image)
                    or not labels.clear or not _event_footer(frame.image)):
                return None
            text = "".join(r["text"] for r in labels.rows)
            if any(pattern.search(text) for pattern in (UNSAFE, CONTEXT, DENIED)):
                return None
            self.phone.check_game()
            shown = re.findall(rb"\bmInputShown=(\S+)", self.phone.cmd("shell", "dumpsys", "input_method"))
            if not shown or any(v != b"false" for v in shown):
                return None
            safe = frame.image.copy()
            safe[:115] = 0
            safe[-115:] = 0
            return safe
        except Exception:
            return None

    def _read_menu(self, phase, read):
        """Retry only a local read. Never replay a gesture or accept a model target."""
        log = getattr(getattr(self, "runner", None), "screen_log", None)
        if log is not None:
            from .vmos_visit import VmosVisit
            if not isinstance(self, VmosVisit):
                log = None
        previous = None
        waited = False
        while True:
            self._menu_frame = None
            # Acquisition, unsafe labels and ownership failures cannot enter the retry path.
            frame, labels = self.screen()
            if (phase == "events" or log is not None) and (not self.identity or not self.identity.owns(frame.image)):
                raise UnsafeMenu("無法核對選單所屬角色，已停止操作。")
            try:
                result = read(frame, labels)
                if phase == "events":
                    self.note_menu_frame(frame, labels, self.scan_stage)
            except UnsafeMenu:
                raise
            except Unrecognized:
                if log is None or waited:
                    raise
                if previous is None:
                    previous = frame
                    self.pause(.4)
                    continue
                from .vmos_unknown import consult
                # Transitions are useful context. The observer screens each image
                # independently and can only ask us to read again or stop.
                self.check()
                elapsed_ms = int((frame.captured - previous.captured) * 1000)
                decision = consult(self.phone, frame, self.identity, log, phase=phase,
                                   previous=previous.image, elapsed_ms=elapsed_ms, last_action=self.last_action)
                if decision == "stop":
                    raise UnsafeMenu("畫面有操作風險，已停止操作。") from None
                if decision != "wait":
                    raise
                waited = True
                self.pause(2)
                continue
            if log is not None:
                log.known()
            return frame, labels, result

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

    def _inventory_menu(self, frame, labels):
        cue = labels.inventory()
        slots = set()
        if cue == "home":
            if self.sp is not None:
                return cue, None, slots
            action = "cards"
        elif cue == "cards":
            action = "sp" if 12 in self.seen_slots else "deck"
        elif cue == "deck":
            slots = set(live_markers(frame.image))
            action = "home" if 12 in slots else "scroll"
        elif cue == "sp":
            action = "home"
        else:
            raise Unrecognized("未能核對卡組頁。")
        return cue, labels.navigation(cue, action), slots

    def inventory(self):
        self.update("正在讀取主卡組和 SP", phase="inventory")
        self.seen_slots = set()
        for _ in range(16):
            frame, labels, (cue, menu, slots) = self._read_menu("sync", self._inventory_menu)
            if cue == "home" and self.sp is not None:
                self.confirm_home(frame, labels)
                return
            if cue == "deck" and not slots - self.seen_slots:
                raise Unrecognized("沒有看清新的主卡位置，已停止捲動。")
            self.move_verified(frame, menu)
            if cue == "deck":
                self.seen_slots.update(slots)
                self.deck.append(frame.image)
            elif cue == "sp":
                self.sp = frame.image
        raise Unrecognized("卡組讀取未完成。")

    def open_special(self):
        home, _, menu = self._read_menu("events", lambda f, labels: labels.navigation("home", "special"))
        self.move_verified(home, menu)

    def return_from_event(self, frame, labels, cue, context):
        self.move_verified(frame, labels.navigation(cue, "home", context))
        home, labels, _ = self._read_menu("events", lambda f, l: l.navigation("home", "observe"))
        self.confirm_home(home, labels)

    def scan(self):
        self.scan_error = ""
        self.scan_stage = "home"
        self.scan_home = False
        self.update("正在核對活動清單", phase="inventory")
        results, events, remaining = [], {}, []

        def retain():
            # Only this visit's verified tiers belong to the new list.
            self.activities = {**snapshot(results), "events": events.copy()}

        def event_list(first, banner):
            now = datetime.now(timezone.utc)
            items = listing(banner.clear, now)
            if not items:
                raise Unrecognized("未能讀取活動清單。")
            return now, items

        def detail_link(frame, labels):
            try:
                return _event_link(labels, jp, until, "collab")
            except _NoEventLink:
                if not labels.event_page("collab", jp):
                    raise
                # We can recognize the detail page without a supported dungeon.
                return None

        def difficulty(frame, labels):
            if not labels.event_page("difficulty", jp):
                raise Unrecognized("未能辨認活動難度頁。")

        def go_home(frame, labels, cue, context=""):
            self.scan_stage = "return_home"
            self.return_from_event(frame, labels, cue, context)
            self.scan_home = True

        for _ in range(4):
            self.scan_stage = "home"
            self.scan_home = False
            self.open_special()
            self.last_action = "special"
            self.scan_stage = "event_list"
            first, banner, (now, items) = self._read_menu("events", event_list)
            if not results:
                results = items
                remaining = [i for i in items if candidate(items, i)]
                retain()
                self.update(f"已讀取 {len(results)} 個活動。")

            # A later visit may only open an original, still-unique dated banner.
            while remaining:
                item = remaining.pop(0)
                jp, until = item["title"], item["until"]
                try:
                    entry = _event_link(banner, jp, until, "event_list")
                except _NoEventLink:
                    item["status"] = "unverified"
                    self._scan_failure("menu_unverified")
                    retain()
                    continue
                break
            else:
                go_home(first, banner, "event_list")
                break

            self.move_verified(first, entry)
            self.scan_stage = "collab"
            second, detail, link = self._read_menu("events", detail_link)
            if link is None:
                item["status"] = "unverified"
                retain()
                self._scan_failure("incomplete_tiers")
                go_home(second, detail, "collab", jp)
            else:
                self.move_verified(second, link)
                self.scan_stage = "difficulty"
                third, levels, _ = self._read_menu("events", difficulty)
                images = [first.image, second.image, third.image]
                rows = [banner.clear, detail.clear, levels.clear]
                found = {}
                for row in levels.clear:
                    match = title(row)
                    if not match or match[0] != jp:
                        continue
                    try:
                        data, _ = extract_open(images, rows, now, NAME, *match, tier_offset=self.tier_offset)
                    except Unrecognized:
                        continue
                    if data["until"] == until:
                        data.pop("regions")
                        found[event_key(data)] = data
                if not found:
                    self._scan_failure("incomplete_tiers")
                events.update(found)
                item.update(levels=list(found), locked=locked(levels.clear),
                            status="ready" if found else "unverified")
                retain()
                # No tier selection or departure. Save the reading before the return gesture.
                go_home(third, levels, "difficulty", jp)
            if not remaining:
                break

        self.scan_stage = "done"
        if any(item["status"] in ("pending", "unverified") for item in results):
            self.scan_error = "部分活動的難度仍待核對。"

    def session(self):
        if self.enrol is not None:
            self.bind()
        else:
            self.login()
        if not self.events_only:
            try:
                self.inventory()
            except UnsafeMenu:
                raise
            except Unrecognized:
                self.check()
                self.incomplete = True
                self.update("主頁已確認，部分裝備未核對，保留上次裝備資料。", tone="warn")
                return 1
        try:
            self.scan()
        except UnsafeMenu as exc:
            unconfirmed = str(exc) in ("未收到 VMOS 操作確認，沒有重送。", "沒有收到手機操作確認，沒有重送。")
            self._scan_failure("unconfirmed_input" if unconfirmed else "protected", protected=True)
            raise
        except Unrecognized as exc:
            if not self.scan_home:
                self._scan_failure({
                    "選單已變更，沒有繼續操作。": "menu_changed",
                    "模型與本地選單核對結果不一致，沒有送出操作。": "model_disagreement",
                }.get(str(exc), "menu_unverified"))
            self.check()
            # Do not forward arbitrary OCR text, account identifiers or upstream errors.
            self.scan_error = {
                "home": "未能從首頁開啟特別地下城。",
                "event_list": "未能核對活動清單或橫幅。",
                "collab": "未能核對活動詳情或地下城入口。",
                "difficulty": "未能核對活動難度頁。",
                "return_home": "未能確認已返回角色首頁。",
            }[self.scan_stage]
            if str(exc) in ("選單已變更，沒有繼續操作。", "未能核對活動選單或首頁按鈕。",
                            "模型與本地選單核對結果不一致，沒有送出操作。"):
                self.scan_error += str(exc)
            if self.scan_home:
                self.scan_error += "已返回角色首頁。"
            elif self.scan_stage not in ("home", "return_home"):
                self.scan_error += "未能確認已返回角色首頁。"
        except Exception:
            self._scan_failure("worker_error")
            raise
        if self.scan_error:
            self.update(self.scan_error, tone="warn")
        return 1

    def read_home(self, image):
        return header(image, True)

    def read(self):
        if not self.images:
            raise Unrecognized("未確認角色首頁。")
        result = self.read_home(self.images[0])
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
