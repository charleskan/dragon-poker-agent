"""Read-only game menu visit with a short, verified sequence of gestures."""

import asyncio
import time

import cv2 as cv

from drapo.device import PACKAGE
from drapo.agent_input import Proposal
from drapo.route import Route
from drapo.stream import SessionGuard, require_foreground, verified_menu
from drapo.registration import Unrecognized
from drapo.window import FrameWindow
from drapo.semantic import Router
from scripts.play_session import PLAY
from .identity import Identity
from .game import sample, page, markers, observe, stamp, header, stamina, record
from .update import PACKS, download_error, download_progress, resource_prompt

# Targets are checked in a narrow region after a separate page + character
# check. No purchase, claim, move-card, save, replace, battle or generic OK.
LINKS = {
    "special": ("home", "home", (204, 918, 132, 47)),
    "cards": ("home", "home", (197, 1105, 52, 26)),
    "deck": ("cards", "cardA", (29, 762, 81, 28)),
    "home": ("deck", "main", (15, 1097, 60, 31)),
    "sp": ("cards", "cardA", (35, 856, 69, 31)),
}
LOGIN = {"start", "startup_retry", "startup_timeout", "daily_bonus", "collab_bonus", "clear_notice"}


def locate(image, key):
    _, refname, (x, y, w, h) = LINKS[key]
    patch = cv.cvtColor(sample(refname)[y : y + h, x : x + w], cv.COLOR_BGR2GRAY)
    band = cv.cvtColor(image[y - 6 : y + h + 6, x - 6 : x + w + 6], cv.COLOR_BGR2GRAY)
    xy = Route.locate(band, patch)
    if not xy:
        raise Unrecognized("沒有看清楚指定按鈕，停止讀取。")
    return {"op": "tap", "x": 2 * (xy[0] + x - 6), "y": 2 * (xy[1] + y - 6)}


class Visit:
    """No method takes user coordinates. Unrecognized pages cause a stop."""

    menu_max_age = 10

    def __init__(
        self,
        identity,
        update,
        *,
        allow_resource=False,
        allow_restart=False,
        folder=None,
        enrol=None,
        character=None,
        router=None,
        events_only=False,
        cloud_setup=False,
        installation=None,
        store_requested=None,
        prepare_play=None,
    ):
        self.identity = identity
        self.update = update
        self.allow_resource = allow_resource
        self.allow_restart = allow_restart
        self.home_seq = None
        self.images = []
        self.at = None
        self.folder = folder
        self.events_only = events_only
        self.incomplete = False
        self.enrol = enrol
        self.cloud_setup = cloud_setup
        self.installation = installation
        self.store_requested = store_requested
        self.prepare_play = prepare_play
        self.character = character
        self.activities = None
        self.router = router
        self.window = FrameWindow.menu(max_age=self.menu_max_age)
        if self.router:
            self.router.window = self.window

    async def __call__(self, phone, args, stop):
        # Inventory has no timed poker turns. Use sparse guarded observations
        # from launch to the SP screen and leave the video transport disabled.
        self.guard = SessionGuard(stop, 820 if self.enrol is None else 1000)
        self.cancel = stop
        self.phone = phone
        self.args = args
        if self.enrol is not None:
            await asyncio.to_thread(self.bind)
        else:
            await asyncio.to_thread(self.login)
        if stop.is_set():
            return 0
        if self.events_only:
            last = await asyncio.to_thread(self.see, "home", self.home_seq)
            self.images = [last.image]
            self.at = stamp()
        else:
            try:
                last = await asyncio.to_thread(self.collect)
            except Unrecognized:
                if not self.images or self.enrol is None or stop.is_set():
                    raise
                self.incomplete = True
                self.update("首頁已核對，裝備頁未能讀取。可稍後重新同步。", tone="warn")
                return 1
        if self.folder is not None and not stop.is_set():
            from .scout import Scout

            try:
                await asyncio.to_thread(Scout(self).run, last)
            except Unrecognized:
                self.update("活動畫面未能完整核對，保留已確認的資料。", tone="warn")
        return 1

    def game_installed(self):
        # Discard the package list immediately. Never examine a login screen.
        try:
            result = self.phone.call("POST", self.phone.path + "/action", {"op": "installed"})
        except (RuntimeError, OSError, ValueError):
            return False
        packages = result.get("packages")
        return isinstance(packages, list) and PACKAGE in packages

    def start_handoff(self):
        self.check()
        if not self.cloud_setup or self.game_installed():
            self.check()
            self.phone.act(dict(op="open_app", package=PACKAGE))
            self.update("請在專屬手機的遊戲內完成引繼。進入角色首頁後，在這裡確認。", phase="handoff")
            return False
        self.open_play()
        return True

    def open_play(self):
        self.check()
        if not self.cloud_setup or self.enrol.is_set():
            return
        message = "已請手機開啟日版遊戲的 Google Play 頁。請登入及安裝，完成後會嘗試開啟遊戲。"
        try:
            self.phone.call(
                "POST",
                self.phone.path + "/action",
                {
                    "op": "intent",
                    "intent": {
                        "action": "android.intent.action.VIEW",
                        "package": PLAY,
                        "data": "market://details?id=" + PACKAGE,
                    },
                },
            )
        except (RuntimeError, OSError, ValueError):
            message = "未能確認商店頁。請在專屬手機的 Google Play 搜尋「ドラゴンポーカー」並安裝。"
        if self.installation:
            self.installation(True)
        self.update(message, phase="handoff")

    def installed_during_handoff(self):
        self.check()
        if self.enrol.is_set() or not self.game_installed():
            return False
        # Leave time for the read-only package query before checking Play
        # and, at most once, opening the game in a two-request burst.
        self.pause(0.6)
        if self.enrol.is_set():
            return True
        if self.installation:
            self.installation(False)
        message = "已偵測到遊戲，請在專屬手機開啟並完成引繼。"
        try:
            # Avoid interrupting a different foreground app or a sign-in flow.
            active = self.phone.call(
                "POST", self.phone.path + "/action", {"op": "app_info", "package": PLAY}
            )
            if (
                isinstance(active.get("data"), dict)
                and active["data"].get("foreground") is True
                and not self.enrol.is_set()
                and not self.guard.is_set()
            ):
                self.phone.act(dict(op="open_app", package=PACKAGE))
                message = "已請手機開啟遊戲，請在遊戲標題頁完成引繼。"
        except (RuntimeError, OSError, ValueError):
            pass
        self.update(message, phase="handoff")
        return True

    def wait_for_home(self):
        until = time.monotonic() + 600
        if self.prepare_play:
            # Account setup ends at verified foreground. During the actual
            # game transfer, no observations are taken before home confirmation.
            self.prepare_play(self, until)
            installing = False
            self.update("請管理員在遊戲內完成引繼，到達指定角色首頁後確認。", phase="handoff")
        else:
            installing = self.start_handoff()
        check_at = time.monotonic() + 10
        reopen_at = time.monotonic() + 1.2
        while not self.enrol.wait(0.25):
            self.check()
            if time.monotonic() >= until:
                raise Unrecognized("等候引繼已滿 10 分鐘，已結束連線。")
            if (
                installing
                and self.store_requested is not None
                and self.store_requested.is_set()
                and time.monotonic() >= reopen_at
            ):
                # Recover a store page lost during Google sign-in. Do not extend
                # the paid waiting period or accept arbitrary packages/URLs.
                self.open_play()
                self.store_requested.clear()
                reopen_at = time.monotonic() + 1.2
                check_at = max(check_at, reopen_at)
            elif installing and time.monotonic() >= check_at:
                installing = not self.installed_during_handoff()
                check_at = time.monotonic() + 10

    def bind(self):
        self.pause(6)
        self.wait_for_home()
        self.check()
        self.update("正在核對角色首頁和登記名稱", phase="login")
        require_foreground(self.phone)
        first = self.frame()
        try:
            identity = Identity.from_home(first.image)
        except ValueError:
            raise Unrecognized("未能核對遊戲首頁，沒有綁定或送出任何點擊。") from None
        if page(first.image, identity) != "home":
            raise Unrecognized("請先停留在遊戲角色首頁。")
        if self.identity and not self.identity.owns(first.image):
            raise Unrecognized("這部裝置顯示的角色與原本不符，已停止換機。")
        self.note(first, "home")
        self.pause(0.55)
        last = self.frame(first.seq)
        if page(last.image, identity) != "home":
            raise Unrecognized("兩次讀取的角色首頁不一致。")
        self.note(last, "home")
        self.stable()
        from .imports import matches_name

        if not all(matches_name(f.image, self.character) for f in (first, last)):
            raise Unrecognized("角色名稱不符或字樣不清楚，沒有綁定。")
        self.identity = identity
        self.home_seq = last.seq
        self.identity.replace_names(self.args.calibrated)

    def note(self, f, cue, key=()):
        if not self.router:
            return
        if not self.window.push(
            f.image, at=f.captured, received=f.received, number=f.seq, sequence=f.seq, cue=cue, key=key
        ):
            raise Unrecognized("畫面過期或順序不符，沒有繼續操作。")
        if cue == "unknown":
            return
        d = self.router.decide(cue)
        if d.handler == "recovery" and cue not in ("download_error", "unknown_size"):
            raise Unrecognized("畫面狀態有歧義，已停止操作。")

    def stable(self):
        if self.router and not self.window.stable(time.monotonic()):
            raise Unrecognized("沒有足夠的新畫面核對操作，已停止。")

    def pause(self, seconds):
        self.cancel.wait(seconds)
        self.check()

    def frame(self, after=None):
        self.check()
        start = time.monotonic()
        f = self.phone.observe()
        f.captured, f.received = start, time.monotonic()
        if (
            f.package != PACKAGE
            or (f.width, f.height) != (1080, 2400)
            or type(f.seq) != int
            or f.seq < 0
        ):
            raise Unrecognized("需要已登記手機的日版遊戲畫面。")
        if after is not None and f.seq != after + 1:
            raise Unrecognized("畫面控制序號不連續，已停止同步。")
        f.image = cv.resize(f.image, (540, 1200), interpolation=cv.INTER_AREA)
        return f

    def identify(self, f):
        if download_error(f):
            return "download_error", None
        pack = resource_prompt(f)
        if pack:
            return pack
        route = self.args.calibrated
        item = route.match(f)
        if item and item[0] == route.steps[0] and page(f.image, self.identity) == "home":
            return "home", None
        if item and item[0] in LOGIN:
            return item
        return None, None

    def open_game(self):
        self.check()
        self.phone.act(dict(op="open_app", package=PACKAGE))
        self.pause(24)

    def login(self):
        self.pause(6)
        if getattr(type(self.phone), "transport", None) == "adb":
            self.open_game()
            self.update("正在核對自管裝置的登入畫面", phase="login")
            self.reach_home()
            return
        for delay in (0, 5, 10):
            self.pause(delay)
            r = self.phone.call("POST", self.phone.path + "/op", dict(op="ip_check", args={}))
            if r.get("data", {}).get("ok") is True:
                break
        else:
            raise Unrecognized("手機網絡未就緒，沒有進入遊戲。")
        self.open_game()
        self.update("正在以間隔截圖核對登入畫面", phase="login")
        self.reach_home()

    def reach_home(self):
        after = None
        last = None
        seen = None
        first = began = progress = time.monotonic()
        loading = False
        confirmed = False
        restarted = False
        retries = actions = 0
        high = reported = -1
        while time.monotonic() - began < 410 and actions < 10:
            f = self.frame(after)
            after = f.seq
            now = time.monotonic()
            name, action = self.identify(f)
            percent = download_progress(f) if not name else None
            cue = name or ("progress" if percent is not None else "unknown")
            self.note(f, cue, tuple(sorted((action or {}).items())))
            if name == "home":
                self.home_seq = f.seq
                return
            if not name:
                if percent is not None and percent > high:
                    # A progressing transfer is not a stalled menu. Never
                    # reset on a frozen bar, a backward jump or a blank frame.
                    high = percent
                    progress = now
                    loading = True
                    if reported < 0 or percent >= reported + 5:
                        self.update(f"正在下載遊戲資源，畫面進度約 {percent}%", phase="download")
                        reported = percent
            if name != seen:
                first = now
                seen = name
            if now - progress > (130 if loading else 100):
                break
            if self.router and not name and percent is None and not loading and now - first > 40:
                plan = self.router.recover(f.image)
                if plan == "stop":
                    raise Unrecognized("未辨認到可操作的登入畫面，請在遊戲內核對。")
            if not name or (name == last and name not in ("startup_timeout", "startup_retry")):
                self.pause(4 if loading else 2)
                continue
            if name == "unknown_size":
                raise Unrecognized("遊戲要求下載新資源，大小未能核對，沒有按確認。")
            if name in PACKS and (not self.allow_resource or confirmed):
                if confirmed:
                    raise Unrecognized("仍然要求下載遊戲資料，沒有再次確認。")
                raise Unrecognized(f"遊戲需要 {name[5:]} MB 資源更新。請由管理員在同步時允許這次下載。")
            if name == "download_error":
                if restarted or not self.allow_restart:
                    raise Unrecognized("遊戲回報資料下載失敗。已保留上次遊戲資料。")
                if now - first < 15:
                    self.pause(3)
                    continue
            if name in ("startup_retry", "startup_timeout"):
                if retries >= 2:
                    if now - first > 7:
                        raise Unrecognized("登入重試後仍無法連線，請稍後再同步。")
                    self.pause(2)
                    continue
                if now - first < (22, 45)[retries]:
                    self.pause(3)
                    continue
            # The title can appear before the game's network is usable.
            if name == "start" and now - began < 43:
                self.pause(3)
                continue
            self.pause(0.65)
            before = time.monotonic()
            fresh = self.frame(f.seq)
            after = fresh.seq
            if self.identify(fresh) != (name, action):
                self.window.reset()
                continue
            self.note(fresh, name, tuple(sorted((action or {}).items())))
            require_foreground(self.phone)
            self.check()
            self.stable()
            if time.monotonic() - before > 10:
                raise Unrecognized("核對登入畫面逾時，沒有送出操作。")
            if name == "download_error":
                # A loading overlay can cover the error button. Only restart
                # the verified game once, when explicitly enabled by an admin.
                self.update("遊戲資料下載失敗，依設定重新開啟遊戲一次", phase="login", tone="warn")
                if hasattr(type(self.phone), "close_game"):
                    self.phone.close_game()
                else:
                    self.phone.call(
                        "POST", self.phone.path + "/action", dict(op="close_app", package=PACKAGE)
                    )
                self.window.reset(time.monotonic(), reconnect=True)
                self.pause(4)
                self.open_game()
                restarted = True
                progress = time.monotonic()
                last = seen = after = None
                continue
            ack = self.phone.act(action, frame=fresh)
            if type(ack.get("seq")) != int or ack["seq"] <= fresh.seq:
                raise Unrecognized("未收到登入按鈕確認，沒有重送。")
            self.args.report(page=name, sent=True)
            self.window.reset(time.monotonic())
            after = ack["seq"]
            last = name
            actions += 1
            retries += int(name in ("startup_retry", "startup_timeout"))
            if name in PACKS:
                confirmed = loading = True
                high = reported = -1
            first = progress = time.monotonic()
            self.pause(4)
        if high >= 0:
            raise Unrecognized(f"下載進度最後約 {high}%，時限內未能核對角色首頁。")
        if loading:
            raise Unrecognized("已確認資源下載，時限內未能核對角色首頁。")
        raise Unrecognized("未能核對角色首頁，沒有讀取角色資料。")

    def check(self):
        if self.guard.is_set():
            raise Unrecognized("已停止同步，未確認的資料不會寫入。")

    def recover_menu(self, f, known=None):
        def verify():
            return (
                self.enrol is None
                and self.home_seq is not None
                and verified_menu(self.phone, self.identity, f.image, self.guard)
            )

        plan = self.router.recover(f.image, verify=verify)
        sequence = f.seq
        if isinstance(plan, Proposal):
            plan, sequence = self.router.agent.apply_menu(
                plan,
                phone=self.phone,
                sequence=sequence,
                identity=self.identity,
                cancelled=self.guard.is_set,
                known=known or (lambda item: bool(page(item.image, self.identity))),
                pause=self.pause,
            )
        if plan == "wait":
            self.pause(3)
        # Any resumed operation must collect fresh evidence after a stall.
        if plan != "stop":
            self.window.reset(time.monotonic())
        return plan, sequence

    def see(self, want=None, after=None):
        for _ in range(6):
            f = self.frame(after)
            after = f.seq
            cue = page(f.image, self.identity)
            self.note(f, cue or "unknown")
            if cue and (not want or cue == want):
                return f
            if not cue and self.router:
                plan, after = self.recover_menu(f)
                if plan == "stop":
                    break
            time.sleep(0.65)
        raise Unrecognized("未能核對角色或選單，沒有繼續操作。")

    def move(self, key, first):
        scroll = key == "scroll"
        want = "deck" if scroll else LINKS[key][0]
        if key == "home":
            want = page(first.image, self.identity)
            if want not in ("sp", "deck", "cards"):
                raise Unrecognized("目前選單不能直接回到首頁。")
        begin = time.monotonic()
        epoch = self.window.epoch
        if self.router:
            time.sleep(0.1)
        last = self.see(want, first.seq)
        if self.router and self.window.epoch != epoch:
            # An intervening overlay invalidates every pre-overlay observation.
            first, begin = last, time.monotonic()
            self.pause(0.12)
            last = self.see(want, first.seq)
        if scroll:
            mark = markers(first.image)
            if len(mark) < 2 or mark != markers(last.image):
                raise Unrecognized("卡組清單仍在移動，已停止捲動。")
            action = dict(op="swipe", x=424, y=1984, x2=424, y2=1336, ms=1400)
        else:
            action = locate(first.image, key)
            if locate(last.image, key) != action:
                raise Unrecognized("選單位置已變更。")
        require_foreground(self.phone)
        self.check()
        self.stable()
        if time.monotonic() - begin > 10:
            raise Unrecognized("核對畫面逾時。")
        ack = self.phone.act(action, frame=last)
        if type(ack.get("seq")) != int or ack["seq"] <= last.seq:
            raise Unrecognized("未收到操作確認，沒有重送。")
        self.window.reset(time.monotonic())
        time.sleep(2.6 if scroll else 3.9)
        return self.see(None, ack["seq"])

    def collect(self):
        current = self.see("home", self.home_seq)
        self.at = stamp()
        self.images = [current.image]
        self.update("已核對角色，正在讀取主卡組和 SP", phase="inventory")
        slots = set()
        deck_done = sp_done = False
        previous = None
        for _ in range(18):
            self.check()
            cue = page(current.image, self.identity)

            def lobby():
                self.images[0] = current.image
                return "cards"

            def inventory():
                nonlocal deck_done, sp_done
                if cue == "cards":
                    return "sp" if deck_done else "deck"
                if cue == "sp":
                    if not sp_done:
                        self.images.append(current.image)
                    sp_done = True
                    return "home"
                if cue != "deck":
                    return None
                seen = set(markers(current.image))
                if seen - slots:
                    self.images.append(current.image)
                    slots.update(seen)
                elif previous == "scroll":
                    raise Unrecognized("捲動後未看到新卡片，沒有重複捲動。")
                deck_done = 12 in slots
                if deck_done:
                    self.update(f"已定位 {len(slots)} 張主卡", phase="inventory")
                return "home" if deck_done else "scroll"

            router = self.router or Router()
            key = router.dispatch(
                cue, {"lobby": lobby, "inventory": inventory, "recovery": lambda: None}
            )
            if deck_done and sp_done:
                return current
            if not key or previous == key and key != "scroll":
                raise Unrecognized("尚未確認選單已切換，沒有重覆操作。")
            current = self.move(key, current)
            previous = key
        raise Unrecognized("讀取卡組已達操作上限。")

    def read(self):
        # Run text recognition after power-down, outside the paid lease.
        try:
            return observe(self.images, self.identity)
        except Unrecognized:
            if not self.images or not (self.enrol or self.activities):
                raise
            self.incomplete = True
            return observe(self.images[:1], self.identity)


class Snapshot:
    """Keep only the first home and most recent menu, in memory, off the turn path."""

    def __init__(self, identity, *, verified=False):
        self.identity = identity
        self.verified = verified
        self.home = None
        self.latest = None

    def __call__(self, name, image):
        if not self.identity.owns(image):
            return
        at = stamp()
        self.latest = (image.copy(), at, name)
        if name in ("dungeon", "special") and self.home is None:
            self.home = self.latest[:2]

    def merge(self, profile):
        if self.home:
            image, at = self.home
            home = self.identity.owns(image) if self.verified else page(image, self.identity) == "home"
            if home:
                try:
                    profile = record(profile, header(image, True), "device", at)
                except Unrecognized:
                    pass
        if self.latest:
            image, at, name = self.latest
            balance = stamina(image)
            if balance:
                profile = record(profile, dict(stp=balance[0], capacity=balance[1]), "device", at)
            if name == "depart" and "stp" in profile:
                profile["stp"]["beforeBattle"] = True
        return profile
