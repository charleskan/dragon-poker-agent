"""Private, local normal-dungeon profile for the 720 × 1600 V08.

The shared model uses a smaller status-bar inset. Keep the trial's different
role and STP offsets here instead of changing any production detectors.
"""
from hashlib import sha256
import os
from pathlib import Path
import time

import cv2 as cv

from drapo.device import Frame, PACKAGE
from drapo.quests import read, select_route
from drapo.registration import Unrecognized
from drapo.route import Route, known_route, labels
from drapo.stamina import recognize
from portal.identity import Identity
from portal.menus import normalize
from portal.transfer_screen import Page, rectangles
from scripts.vmos_trial import require


ROOT = Path("private")
TEMPLATES = (
    "quests/outcomes.npz", "quests/home.png", "quests/normal/stages.png",
    "quests/normal/party.png", "quests/normal/areas.png", "samples/quest-start.png",
    "quests/login/daily.jpg", "quests/login/bonus.png", "quests/login/notice.png",
    "quests/login/title.png",
)
# Only the STP label and number strip from a visually verified full 855/855
# gauge. No account, device or other status-bar data is in this fingerprint.
FULL_SHA = "5ada2e97fbe71591bd81d567c3f05497b9290af2a2d42b089d53ec28d3be8e5a"
GLYPHS = ((0, 40), (135, 132), (161, 11), (172, 11), (183, 11), (198, 12),
          (212, 11), (223, 11), (234, 11))


def role(image):
    return cv.cvtColor(normalize(image)[43:63, 18:126], cv.COLOR_BGR2GRAY)


class V08Identity(Identity):
    def owns(self, image):
        return self.matches(role(image))

    @classmethod
    def capture(cls, image):
        label = role(image)
        require((label > 160).sum() >= 45)
        return cls(cv.imencode(".png", label)[1].tobytes())


def gauge(image):
    return normalize(image)[81:98, 134:423]


def full_sample(state):
    path = state / "stp-row.png"
    if not path.is_file():
        return None
    require(not path.is_symlink() and path.stat().st_size < 128000)
    image = cv.imread(str(path))
    require(image is not None and image.shape == (104, 289, 3))
    strip = image[81:98]
    digest = sha256(b"".join(strip[:, x:x+w].tobytes() for x, w in GLYPHS[:2]))
    require(digest.hexdigest() == FULL_SHA)
    return strip.copy()


def full_gauge(strip, reference):
    if reference is None or strip.shape != reference.shape:
        return False
    for x, w in GLYPHS:
        a, b = [cv.cvtColor(row[:, x:x+w], cv.COLOR_BGR2GRAY) for row in (strip, reference)]
        if (cv.absdiff(a, b).mean() > 10 or
                cv.matchTemplate(a, b, cv.TM_CCOEFF_NORMED)[0, 0] < .98):
            return False
    return True


class Areas:
    """The beginner row moves to the bottom when later areas are unlocked."""

    def __init__(self, source):
        self.source = cv.cvtColor(source, cv.COLOR_BGR2GRAY)

    def visible(self, im):
        gray = cv.cvtColor(im, cv.COLOR_BGR2GRAY)
        # Fixed normal-dungeon heading, party type, and shout settings.
        offsets = []
        for x, y, w, h in ((281, 109, 173, 56), (49, 199, 163, 37), (68, 661, 132, 25)):
            sample = self.source[y:y+h, x:x+w]
            roi = gray[y+5:y+h+13, x-3:x+w+3]
            _, peak, _, (u, v) = cv.minMaxLoc(cv.matchTemplate(roi, sample, cv.TM_CCOEFF_NORMED))
            if peak < .94 or cv.absdiff(sample, roi[v:v+h, u:u+w]).mean() > 16:
                return False
            offsets.append(v)
        return max(offsets) - min(offsets) <= 1

    def beginner(self, im):
        if not self.visible(im):
            return None
        # Require a unique full Japanese name + one silver star and the green
        # background. Separately verify the title alone at the same offset.
        gray = cv.cvtColor(im, cv.COLOR_BGR2GRAY)
        point = Route.locate(gray[187:1096, 262:414], self.source[273:318, 270:374])
        if point is None:
            return None
        x, y = point[0] + 262, point[1] + 187
        if not (319 <= x <= 325 and 211 <= y <= 1068):
            return None
        title = self.source[279:298, 274:370]
        patch = gray[y-16:y+3, x-48:x+48]
        if (cv.absdiff(title, patch).mean() > 16 or
                cv.matchTemplate(patch, title, cv.TM_CCOEFF_NORMED)[0, 0] < .94):
            return None
        return "area", dict(op="tap", x=int(2*x), y=int(2*y))


class Grass:
    """Use the existing catalogue, exact STP price and tightly scoped menu labels."""

    def __init__(self, state):
        self.state = state
        self.route = select_route(known_route(ROOT / "pve", "vmos"), "grass")
        self.steps, self.quest = self.route.steps, self.route.quest
        require(self.quest.stp == 9 and self.steps[-2:] == ("stage", "depart"))
        self.full = full_sample(state)
        self.identity = None
        self.areas = Areas(read(self.route.samples["area"]))
        # Include the adjacent silver star. This avoids relying on a 20 px
        # header resampled between two different Android status-bar insets.
        source = read(self.route.samples["stage"])
        self.route.pages["stage"], self.route.anchors["stage"] = labels(
            source, ((270, 190, 116, 49), (273, 264, 154, 22),
                     (273, 264, 33, 22), (334, 312, 143, 24)))
        self.price = cv.cvtColor(source[314:335, 335:415], cv.COLOR_BGR2GRAY)
        self.owner = state / "enrolled.png"
        if self.owner.exists():
            require(not self.owner.is_symlink() and self.owner.is_file()
                    and self.owner.stat().st_mode & 0o077 == 0 and self.owner.stat().st_size < 8192)
            self.bind(V08Identity(self.owner.read_bytes()))

    def bind(self, identity):
        identity.replace_names(self.route)
        self.identity = identity

    def checkpoint(self, first, second):
        """Only an undimmed home page can establish a new role binding."""
        new = self.identity is None
        if new:
            self.bind(V08Identity.capture(first.image))
        for frame in (first, second):
            require(self.identity.owns(frame.image))
            if new:
                page = self.match(frame)
                require(page and page[0] == "dungeon")
        if new:
            with self.owner.open("xb") as out:
                os.fchmod(out.fileno(), 0o600)
                out.write(self.identity.raw)
        return self.identity

    def lobby(self, im):
        """Accept previously verified menu progress, never a departure or battle."""
        if rectangles(im):
            return None
        frame = Frame(im, PACKAGE, 1080, 2400)
        # The title has no character tag. Its three labels include the game
        # logo and copyright line. Never select the lower change-device link.
        page = self.route.match(frame)
        if page and page[0] == "start":
            action = page[1]
            if 450 <= action["x"] <= 550 and 1160 <= action["y"] <= 1300:
                return Page("title", source="logo", start=(action["x"]//2, action["y"]//2))
            return None
        if self.identity is None:
            label = role(im)
            if (label > 160).sum() < 45 or label.std() < 22:
                return None
            V08Identity.capture(im).replace_names(self.route)
            page = self.route.match(frame)
        elif not self.identity.owns(im):
            return None
        if page and page[0] == "clear_notice":
            return Page("clear_notice", (page[1]["x"] // 2, page[1]["y"] // 2))
        if page and page[0] == "dungeon":
            return Page("home", source="dungeon")
        if self.identity:
            if page and page[0] in ("everyone", "area", "stage"):
                return Page("home", source=page[0])
            if not page and self.areas.visible(im):
                return Page("home", source="area")

    def prepare(self, phone, report, *, until):
        """Navigate the non-spending menus only. The stream owns stage + departure."""
        require(self.identity is not None)
        previous = None
        last_seq = -1
        seen = set()
        scrolls = 0
        prior_list = None
        while time.monotonic() < until:
            started = time.monotonic()
            frame = phone.observe()
            require(frame.package == PACKAGE and (frame.width, frame.height) == (1080, 2400)
                    and type(frame.seq) is int and frame.seq > last_seq)
            last_seq = frame.seq
            im = normalize(frame.image)
            require(self.identity.owns(im) and not rectangles(im))
            page = self.match(frame)
            if not page and self.areas.visible(im):
                page = ("scroll", dict(op="swipe", x=862, y=1890, x2=862, y2=638, ms=375))
            if not page or page[0] not in ("dungeon", "everyone", "area", "scroll", "stage"):
                raise Unrecognized("未能核對普通地下城選單，沒有繼續。")
            name, action = page
            listing = im[190:1080, 268:490]
            if (not previous or previous[0] != page or
                    (name in ("area", "scroll") and cv.absdiff(previous[1], listing).mean() >= 3)):
                previous = page, listing.copy()
                time.sleep(.5)
                continue
            require(time.monotonic() < until and time.monotonic() - started < 6)
            require(not (self.state / "grass.lock").exists())
            if name == "stage":
                report("已核對旅立ちエリア及冒険をはじマローン！，正在驗證體力與價格。")
                return
            if name == "scroll":
                require(scrolls < 6 and "area" not in seen)
                if prior_list is not None and cv.absdiff(prior_list, listing).mean() < 3:
                    raise Unrecognized("已到清單底部，沒有找到唯一的旅立ちエリア。")
                prior_list = listing.copy()
                scrolls += 1
                report("正在普通地下城清單尋找一星旅立ちエリア。")
            else:
                require(name not in seen)
                seen.add(name)
            phone.check_game()
            ack = phone.act(action, frame=frame)
            require(isinstance(ack, dict) and type(ack.get("seq")) is int and ack["seq"] > frame.seq)
            previous = None
            time.sleep(3)
        raise Unrecognized("未能在時限內核對初始草原。")

    def match(self, frame):
        if frame.package != PACKAGE or (frame.width, frame.height) != (1080, 2400):
            return None
        page = self.route.match(frame)
        if page and page[0] in (*self.steps, "results", "level_energy", "teammates"):
            return page
        if not page and self.identity and self.identity.owns(frame.image):
            im = normalize(frame.image)
            area = self.areas.beginner(im)
            if area:
                return area
            # The reward headers are 9 px lower on V08. Keep the entire
            # bottom band unmodified. Only the actual Next button can be used.
            aligned = im.copy()
            aligned[100:670] = im[109:679]
            result = self.route.match(Frame(aligned, PACKAGE, 1080, 2400, frame.seq))
            if result and result[0] in ("results", "teammates"):
                return result

    def balance(self, frame):
        if full_gauge(gauge(frame.image), self.full):
            return 855, 855
        im = normalize(frame.image)
        aligned = im.copy()
        aligned[64:96] = im[73:105]
        return recognize(aligned)

    def balance_stable(self, first, second):
        a, b = gauge(first.image), gauge(second.image)
        if cv.absdiff(a, b).mean() >= 10:
            return False
        if full_gauge(a, self.full):
            return full_gauge(b, self.full)
        before = self.balance(first)
        return before is not None and before == self.balance(second)

    def cost_ok(self, page, frame, balance):
        if (not page or page[0] != "stage" or not balance or balance[0] < self.quest.stp
                or not self.route.cost_ok(page, frame, balance)):
            return False
        # Check the full 最大9消費 label next to the matched title, including
        # the neighbouring characters on both sides of the exact digit.
        y = round(page[1]["y"] * 1200 / frame.height) + 39
        region = normalize(frame.image)[y-2:y+23, 334:416]
        if region.shape != (25, 82, 3):
            return False
        gray = cv.cvtColor(region, cv.COLOR_BGR2GRAY)
        _, peak, _, (u, v) = cv.minMaxLoc(cv.matchTemplate(gray, self.price, cv.TM_CCOEFF_NORMED))
        return peak >= .94 and cv.absdiff(gray[v:v+21, u:u+80], self.price).mean() < 19

    def outcome(self, frame):
        if frame.package != PACKAGE or (frame.width, frame.height) != (1080, 2400):
            return None
        # The V08 dialogue layer is 17 px below the original Android profile.
        # Recheck the same victory/defeat artwork before the results handler.
        result = self.route.outcome(frame)
        if result:
            return result
        im = normalize(frame.image)
        aligned = im.copy()
        aligned[:-17] = im[17:]
        return self.route.outcome(Frame(aligned, PACKAGE, 1080, 2400, frame.seq))

    def open_for(self, name):
        return self.route.open_for(name)
