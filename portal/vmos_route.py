"""V08-specific recognition with the existing guarded stream and skill policy."""
import time

import cv2 as cv

from drapo.device import PACKAGE
from drapo.registration import Unrecognized
from .cloud_vision import CloudRoute
from .game import header, record
from .identity import Identity
from .menus import normalize
from .sync import Snapshot
from .vmos_panels import fraction, header_image, left_stp, name_strip, seen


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
    try:
        result = header(header_image(image), True)
    except Unrecognized:
        result = {}
    balance = fraction(image)
    if balance:
        result.update(stp=balance[0], capacity=balance[1])
    return result


class V08Snapshot(Snapshot):
    def merge(self, profile):
        if self.home:
            image, at = self.home
            if self.identity.owns(image) and seen(normalize(image), "home"):
                profile = record(profile, readings(image), "device", at)
        if self.latest:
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


class V08Route(CloudRoute):
    """Only pre-navigate a verified, owned lobby. Spending stays in the guarded stream."""

    def prepare(self, phone, report, stop):
        deadline = time.monotonic() + 100
        previous = prior_list = None
        sent = set()
        scrolls = 0
        while not stop.is_set() and time.monotonic() < deadline:
            start = time.monotonic()
            frame = phone.observe()
            im = normalize(frame.image)
            if not self.identity.owns(im):
                raise Unrecognized("VMOS 角色不符或未到首頁，沒有出發。")
            page = identify(im)
            if not page:
                raise Unrecognized("請先將 VMOS 角色停在遊戲首頁或普通地下城選單。")
            name, action = page
            listing = im[190:1080, 268:490]
            if (not previous or previous[0] != page or
                    name in ("area", "scroll") and cv.absdiff(previous[1], listing).mean() >= 3):
                previous = page, listing.copy()
                stop.wait(.5)
                continue
            if name == "stage":
                report("已核對初始草原，正在確認體力和 9 STP 費用。")
                return
            if name == "scroll":
                if ("area" in sent or scrolls >= 6 or
                        prior_list is not None and cv.absdiff(prior_list, listing).mean() < 3):
                    break
                prior_list = listing.copy()
                scrolls += 1
                report("正在普通地下城清單尋找一星旅立ちエリア。")
            elif name in sent:
                break
            sent.add(name)
            phone.check_game()
            if stop.is_set() or time.monotonic() > min(start + 6, deadline):
                break
            reply = phone.act(action, frame=frame)
            if not isinstance(reply, dict) or reply.get("seq", -1) <= frame.seq:
                break
            previous = None
            stop.wait(3)
        raise Unrecognized("已停止或未能核對初始草原，沒有出發。")

    def match(self, frame):
        if frame.package != PACKAGE or (frame.width, frame.height) != (1080, 2400):
            return None
        if self.quest.key == "grass" and self.identity and self.identity.owns(frame.image):
            im = normalize(frame.image)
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
