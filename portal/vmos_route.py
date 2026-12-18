"""V08-specific recognition with the existing guarded stream and skill policy."""
from functools import partial
import time

import cv2 as cv

from drapo.device import Frame, PACKAGE
from drapo.registration import Unrecognized
from drapo.window import FrameWindow
from .cloud_vision import CloudRoute
from .game import header, record
from .identity import Identity
from .menus import Labels, normalize
from .sync import Snapshot
from .vmos_hud import read_stats
from .vmos_panels import fraction, grass_rewards, header_image, left_stp, name_strip, seen
from .vmos_tiers import FIRST_TIER, TIER_OFFSET, price_row


MENU_MAX_AGE = 20


class NavigationIncomplete(Unrecognized):
    """An owned menu could not be resolved before any uncertain input or departure."""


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
            image, at = self.home
            if self.identity.owns(image) and seen(normalize(image), "home"):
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


class _V08Labels(Labels):
    tier_offset = TIER_OFFSET

    def price_text(self, quest, y):
        if not quest.event:
            return super().price_text(quest, y)
        # Use the same cost reader as the activity scan on the selected row only.
        row = price_row(self.image, FIRST_TIER + quest.row * 115)
        return row["text"] if row else ""


class V08Route(CloudRoute):
    """Only pre-navigate a verified, owned lobby. Spending stays in the guarded stream."""

    screen_log = None
    labels = _V08Labels

    def prepare(self, phone, report, stop, *, snapshot=None):
        from .vmos_unknown import consult
        from .vmos_visit import HOME, event_menu

        deadline = time.monotonic() + 100
        window = FrameWindow.menu(max_age=MENU_MAX_AGE)

        def check_frame(start):
            now = time.monotonic()
            if stop.is_set() or now >= deadline or not 0 <= now - start <= MENU_MAX_AGE:
                raise Unrecognized("已停止或未能核對初始草原，沒有出發。")
            return now

        game = getattr(self.screen_log, "game", None)
        last_cue = last_action = previous_list = prior_list = unknown = None
        waited = returning = False
        transition_until = 0
        sent = set()
        scrolls = 0
        while not stop.is_set() and time.monotonic() < deadline:
            start = time.monotonic()
            frame = phone.observe()
            received = time.monotonic()
            if (frame.package != PACKAGE or (frame.width, frame.height) != (1080, 2400)
                    or type(frame.seq) is not int or frame.seq <= 0):
                raise Unrecognized("未能核對目前遊戲畫面，沒有出發。")
            im = normalize(frame.image)
            page = identify(im)
            # Let the outgoing page disappear. Never replay its tap.
            if not page and received < transition_until:
                window.reset()
                stop.wait(.6)
                continue
            if not self.identity or not self.identity.owns(im):
                raise Unrecognized("VMOS 角色不符或未到首頁，沒有出發。")
            event_cue = event_menu(im) if not page and not sent else None
            if event_cue:
                x, y = HOME
                page = "home", dict(op="tap", x=2*x, y=2*y)
            name, action = page or ("unknown", {})
            if (window.items and frame.seq != window.last_sequence + 1
                    or not window.push(im, at=start, received=received, number=frame.seq, sequence=frame.seq,
                                       cue=name, key=(event_cue, *sorted(action.items())))):
                raise Unrecognized("遊戲畫面已中斷，沒有出發。")
            now = check_frame(start)
            if not page:
                if waited:
                    raise NavigationIncomplete("重新觀察後仍未辨認普通地下城選單，沒有出發。")
                current = Frame(im, frame.package, frame.width, frame.height, frame.seq, start, received)
                if unknown is None or len(window.tail()) < 2:
                    unknown = current
                    stop.wait(.6)
                    continue
                decision = consult(phone, current, self.identity, self.screen_log, phase="menu",
                                   previous=unknown.image, elapsed_ms=round(1000 * (start - unknown.captured)),
                                   last_action=last_action)
                if decision == "unknown":
                    raise NavigationIncomplete("未能辨認普通地下城選單，沒有出發。")
                if decision != "wait" or stop.is_set() or time.monotonic() >= deadline:
                    raise Unrecognized("未能安全核對普通地下城選單，沒有出發。")
                waited = True
                unknown = None
                window.reset(time.monotonic())
                stop.wait(3)
                continue
            unknown = None
            waited = False
            if self.screen_log:
                self.screen_log.known()
            if returning and name != "dungeon":
                raise Unrecognized("尚未確認返回角色首頁，沒有出發。")
            listing = im[190:1080, 268:490]
            unchanged = prior_list is not None and cv.absdiff(prior_list, listing).mean() < 3
            if now < transition_until and (name in sent and name != "scroll" or name == "scroll" and unchanged):
                window.reset()
                stop.wait(.6)
                continue
            if (not window.stable(now) or name in ("area", "scroll") and
                    (previous_list is None or cv.absdiff(previous_list, listing).mean() >= 3)):
                previous_list = listing.copy() if name in ("area", "scroll") else None
                stop.wait(.5)
                continue
            # Learn only after an acknowledged gesture and a fresh, stable destination.
            cue = event_cue or _MENU[name]
            if game and last_action:
                if cue == _DESTINATION[last_action] and (last_action != "scroll" or not unchanged):
                    game.record(last_cue, last_action, cue)
                elif cue == "home" and last_cue in ("everyone", "areas"):
                    game.miss(last_cue, last_action)
            if name == "stage":
                report("已核對初始草原，正在確認體力和 9 STP 費用。")
                return
            if name == "scroll":
                if "area" in sent or scrolls >= 6 or unchanged:
                    raise NavigationIncomplete("普通地下城清單未找到旅立ちエリア，沒有出發。")
                prior_list = listing.copy()
                scrolls += 1
                report("正在普通地下城清單尋找一星旅立ちエリア。")
            elif name in sent:
                raise NavigationIncomplete("選單未切換，沒有重送操作。")
            sent.add(name)
            # Android rechecks the device and foreground under the input lock.
            reply = phone.act(action, frame=frame, before_input=partial(check_frame, start))
            seq = reply.get("seq") if isinstance(reply, dict) else None
            if type(seq) is not int or seq != frame.seq + 1:
                raise Unrecognized("沒有收到手機操作確認，沒有重送。")
            last_cue, last_action, returning = cue, name, name == "home"
            if name == "dungeon" and snapshot is not None:
                snapshot(name, frame.image)
            if name != "scroll":
                report({"home": "已從活動選單返回，正在核對角色首頁。",
                        "dungeon": "已進入普通地下城，等候冒險選單。",
                        "everyone": "已選擇一起冒險，等候區域清單。",
                        "area": "已選擇一星旅立ちエリア，等候初始草原。"}[name])
            window.reset(time.monotonic())
            transition_until = time.monotonic() + 14
            stop.wait(3)
        raise Unrecognized("已停止或未能核對初始草原，沒有出發。")

    def ready(self, window, now, runs):
        # During the grassland departure animation the HUD can be read as
        # unrelated text. No general OCR fallback may propose a confirmation.
        # Wait for a known departure panel in match(), or stop at the idle limit.
        if self.quest.key == "grass" and runs.permit:
            return False
        return super().ready(window, now, runs)

    def match(self, frame):
        if frame.package != PACKAGE or (frame.width, frame.height) != (1080, 2400):
            return None
        if self.quest.key == "grass" and self.identity and self.identity.owns(frame.image):
            im = normalize(frame.image)
            if seen(im, "depart_414"):
                return "depart", dict(op="tap", x=820, y=1337)
            if seen(im, "depart"):
                return "depart", dict(op="tap", x=820, y=1353)
            if seen(im, "results"):
                return "results", dict(op="tap", x=538, y=2258)
            page = identify(im)
            if page and page[0] != "scroll":
                return page
        return super().match(frame)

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
        if self.quest.key != "grass":
            return super().cost_ok(page, frame, balance)
        return bool(page and page[0] == "stage" and balance and balance[0] >= self.quest.stp == 9
                    and seen(normalize(frame.image), "stage") and self.match(frame) == page)
