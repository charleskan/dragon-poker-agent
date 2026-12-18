"""V08-specific recognition with the existing guarded stream and skill policy."""
from functools import partial
import time

import cv2 as cv

from drapo.device import PACKAGE
from drapo.jev_screen import _still
from drapo.registration import Unrecognized
from .cloud_vision import CloudRoute
from .game import header, record
from .identity import Identity
from .menus import normalize
from .menu_session import MENU_MAX_AGE, MenuSession, NavigationIncomplete, _masked, device_action
from .sync import Snapshot
from .vmos_hud import read_stats
from .vmos_panels import fraction, grass_rewards, header_image, left_stp, name_strip, seen


class V08Identity(Identity):
    def owns(self, image):
        return self.matches(cv.cvtColor(name_strip(image), cv.COLOR_BGR2GRAY))

    @classmethod
    def capture(cls, image):
        tag = cv.cvtColor(name_strip(image), cv.COLOR_BGR2GRAY)
        if (tag > 160).sum() < 45:
            raise Unrecognized("沒有看清楚 VMOS 上的角色名稱。")
        try:
            return cls(cv.imencode(".png", tag)[1].tobytes())
        except ValueError:
            raise Unrecognized("角色標籤不清楚，沒有綁定。") from None


def readings(image):
    # Keep the V08 digits independent of OCR for the other optional fields.
    result = read_stats(image)
    if "stp" not in result:
        balance = fraction(image)
        if balance:
            result.update(stp=balance[0], capacity=balance[1])
    try:
        return header(header_image(image), True, hud=result)
    except Unrecognized:
        return result


class V08Snapshot(Snapshot):
    def merge(self, profile):
        if self.home:
            # Snapshot only stores an owned lobby on a confirmed dungeon or Special step.
            image, at = self.home
            profile = record(profile, readings(image), "device", at)
        if self.latest and (not self.home or self.latest[0] is not self.home[0]):
            image, at, name = self.latest
            value = fraction(image)
            if value:
                profile = record(profile, dict(stp=value[0], capacity=value[1]), "device", at)
            if name == "depart" and "stp" in profile:
                profile["stp"]["beforeBattle"] = True
        return profile


def identify(im):
    if seen(im, "home"):
        return "dungeon", dict(op="tap", x=177, y=1932)
    if seen(im, "everyone"):
        return "everyone", dict(op="tap", x=530, y=614)
    if seen(im, "areas"):
        # Both pages have the same top navigation. Require the list scrollbar
        # for a swipe, plus the beginner name and single star for a row tap.
        if seen(im, "stage"):
            return "stage", dict(op="tap", x=700, y=569)
        if (im[191:1083, 526:535].min(axis=2) > 110).mean() > .55:
            if seen(im, "beginner"):
                return "area", dict(op="tap", x=644, y=2090)
            return "scroll", dict(op="swipe", x=862, y=1890, x2=862, y2=638, ms=375)


# identify() names the available gesture, while experience names the visible menu.
_MENU = {"dungeon": "home", "everyone": "everyone", "area": "areas", "scroll": "areas", "stage": "stage"}
_DESTINATION = {"home": "home", "dungeon": "everyone", "everyone": "areas", "scroll": "areas", "area": "stage"}


class V08Route(CloudRoute):
    """Only pre-navigate a verified, owned lobby. Spending stays in the guarded stream."""

    screen_log = None

    def reset(self):
        super().reset()
        self.menu_session = MenuSession()
        self.selected_event = False

    def acknowledge(self, page):
        if page and self.candidate and self.candidate[2] == page:
            if page[0] in ("event_list", "collab"):
                self.selected_event = True
            elif page[0] == "special":
                self.selected_event = False
        super().acknowledge(page)
        self.menu_session.progress()

    def prepare(self, phone, report, stop, *, snapshot=None):
        from drapo.jev_prompts import _CONDITIONS
        from drapo.jev_screen import _gesture
        from .jev_menu import point, read_menu
        from .menus import UnsafeMenu
        from .vmos_unknown import keyboard_hidden

        deadline = time.monotonic() + 100
        goal = "Reach the ordinary dungeon's 旅立ちエリア stage list for はじまりの草原 without selecting a stage."
        options = {key: _CONDITIONS[key] for key in ("dungeon", "everyone", "area", "scroll")}
        # Only recognize the list here. The stream verifies STP and controls departure.
        options["stage"] = ("旅立ちエリア stage selection showing 冒険をはじマローン！ and STP costs", None)
        home = "the Home button in the bottom navigation bar"
        events = {
            "event_list": ("Special dungeon event banner list with Home available", home),
            "collab": ("Special event details with a dungeon entrance and Home available", home),
            "difficulty": ("Special event difficulty list with Home available", home),
        }

        def check_frame(start):
            now = time.monotonic()
            if stop.is_set() or now >= (session.until or deadline) or not 0 <= now - start <= MENU_MAX_AGE:
                raise Unrecognized("已停止或未能核對初始草原，沒有出發。")
            return now

        def observe():
            nonlocal seq
            start = time.monotonic()
            frame = phone.observe()
            check_frame(start)
            if (frame.package != PACKAGE or (frame.width, frame.height) != (1080, 2400)
                    or type(frame.seq) is not int or frame.seq <= 0
                    or seq is not None and frame.seq != seq + 1):
                raise Unrecognized("未能核對目前遊戲畫面，沒有出發。")
            seq = frame.seq
            im = normalize(frame.image)
            if not self.identity or not self.identity.owns(im):
                raise Unrecognized("VMOS 角色不符或未到首頁，沒有出發。")
            if not keyboard_hidden(phone):
                raise UnsafeMenu("未能確認鍵盤已關閉，沒有傳送畫面。")
            check_frame(start)
            return frame, im, start

        def send(action, frame, start):
            nonlocal seq
            reply = phone.act(action, frame=frame, before_input=partial(check_frame, start))
            seq = reply.get("seq") if isinstance(reply, dict) else None
            if type(seq) is not int or seq != frame.seq + 1:
                raise Unrecognized("沒有收到手機操作確認，沒有重送。")

        game = getattr(self.screen_log, "game", None)
        session = MenuSession(clock=lambda: time.monotonic())
        last_cue = last_action = prior_list = seq = None
        transition_until = 0
        returning = False
        sent = set()
        scrolls = 0
        while not stop.is_set() and time.monotonic() < deadline:
            frame, im, start = observe()
            choices = options if sent else options | events
            decision = session.read(im, goal=goal, options=choices, last_action=last_action,
                                    screen_log=self.screen_log, seq=seq, at=start, memory=self.memory,
                                    phase="return_home" if returning else "menu", deadline=deadline, reader=read_menu)
            now = check_frame(start)
            choice = decision.choice
            if choice == "wait":
                stop.wait(min(1 + session.duplicates // 3, 3))
                continue
            if choice == "unknown":
                advice = session.review()
                if stop.is_set():
                    raise Unrecognized("已停止普通地下城導航，沒有出發。")
                if advice.choice != "wait":
                    fresh, image, at = observe()
                    action = session.ground(advice, image, seq=seq, at=at)
                    if action:
                        send(device_action(action), fresh, start)
                        session.acknowledge(advice)
                        last_action = last_cue = None
                stop.wait(1)
                continue
            if choice not in choices:
                raise UnsafeMenu("未能安全核對普通地下城選單，沒有出發。")
            name = "home" if choice in events else choice
            cue = choice if name == "home" else _MENU[name]
            if returning and name != "dungeon":
                raise Unrecognized("尚未確認返回角色首頁，沒有出發。")
            unchanged = False
            if last_action == "scroll":
                region, listing = prior_list
                unchanged = cv.absdiff(listing, im[region]).mean() < 3
            if name in sent and (name != "scroll" or unchanged):
                if now < transition_until:
                    stop.wait(.6)
                    continue
                raise NavigationIncomplete("選單未切換，沒有重送操作。")
            session.observed(cue)
            if self.screen_log:
                self.screen_log.known()
            # Learn only from an acknowledged gesture and a fresh, recognized destination.
            if game and last_action:
                if cue == _DESTINATION[last_action] and (last_action != "scroll" or not unchanged):
                    game.record(last_cue, last_action, cue)
                elif cue == "home" and last_cue in ("everyone", "areas"):
                    game.miss(last_cue, last_action)
            if name == "stage":
                report("已核對初始草原，正在確認體力和 9 STP 費用。")
                return
            if name == "scroll":
                if "area" in sent or scrolls >= 6:
                    raise NavigationIncomplete("普通地下城清單未找到旅立ちエリア，沒有出發。")
                box = decision.box
                action = _gesture(frame, box, "scroll")
                region = (slice(round(1200 * box.top), round(1200 * box.bottom)),
                          slice(round(540 * box.left), round(540 * box.right)))
                prior_list = region, im[region].copy()
                scrolls += 1
                report("正在普通地下城清單尋找一星旅立ちエリア。")
            else:
                x, y = point(decision)
                action = dict(op="tap", x=2*x, y=2*y)
            fresh, latest, _ = observe()
            _masked(latest)
            if not _still(im, latest, decision.box):
                raise NavigationIncomplete("普通地下城選單已變更，沒有點擊舊位置。")
            # Use the new control sequence but measure age from the original decision frame.
            send(action, fresh, start)
            session.progress()
            sent.add(name)
            returning = name == "home"
            last_cue, last_action = cue, name
            if name == "dungeon" and snapshot is not None:
                snapshot(name, frame.image)
            if name != "scroll":
                report({"home": "已從活動選單返回，正在核對角色首頁。",
                        "dungeon": "已進入普通地下城，等候冒險選單。",
                        "everyone": "已選擇一起冒險，等候區域清單。",
                        "area": "已選擇一星旅立ちエリア，等候初始草原。"}[name])
            transition_until = time.monotonic() + 14
            stop.wait(3)
        raise Unrecognized("已停止或未能核對初始草原，沒有出發。")

    jev_menus = True

    def probe(self, frame, runs, victory, verify, cancelled):
        from .vmos_play_menu import probe
        return probe(self, frame, runs, victory, verify, cancelled)

    def read_outcome(self, frame):
        # The background reader can flag a missed CLEAR. Only a subsequent
        # Jev menu proposal and a fresh local reward check can advance it.
        if self.reward_clear(frame):
            return "rewards"
        return super().read_outcome(frame)

    def outcome(self, frame):
        if frame.package == PACKAGE and seen(normalize(frame.image), "clear"):
            return "clear"
        return super().outcome(frame)

    def reward_clear(self, frame):
        return bool(self.quest.key == "grass" and frame.package == PACKAGE
                    and self.identity and self.identity.owns(frame.image)
                    and grass_rewards(normalize(frame.image)))

    def balance(self, frame):
        return fraction(frame.image)

    def balance_stable(self, first, second):
        a, b = normalize(first.image), normalize(second.image)
        left = left_stp(a)
        if left != left_stp(b):
            return False
        region = slice(183, 294) if left else slice(280, 394)
        diff = cv.absdiff(a[81:98, region], b[81:98, region])
        return diff.mean() < 7 and diff.max() < 70

    def cost_ok(self, page, frame, balance=None):
        return bool((self.quest.key != "grass" or self.quest.stp == 9)
                    and super().cost_ok(page, frame, balance))
