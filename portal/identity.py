"""Bind menu recognition to a registered character, independently of its label."""

import cv2 as cv
import numpy as np
from drapo.device import PACKAGE, Frame
from drapo.quests import ROOT, read
from drapo.route import known_route
from drapo.vision import normalize

NAME = (18, 35, 108, 20)
ROLE_PAGES = {
    "dungeon": 3,
    "special": 0,
    "daily_bonus": 0,
    "clear_notice": 0,
    "collab_bonus": 0,
    "event_list": 0,
    "collab": 0,
}


def tag(image):
    if image.shape[:2] != (1200, 540):
        image = cv.resize(image, (540, 1200), interpolation=cv.INTER_AREA)
    x, y, w, h = NAME
    return cv.cvtColor(image[y : y + h, x : x + w], cv.COLOR_BGR2GRAY)


class Identity:
    def __init__(self, raw):
        self.label = cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_GRAYSCALE)
        if self.label is None or self.label.shape != (20, 108) or self.label.std() < 22:
            raise ValueError("Invalid character tag")
        self.raw = bytes(raw)

    @classmethod
    def from_home(cls, image):
        if image.shape != (1200, 540, 3):
            raise ValueError("Invalid geometry")
        label = tag(image)
        if (label > 160).sum() < 45:
            raise ValueError("Missing character name")
        result = cls(cv.imencode(".png", label)[1].tobytes())
        route = known_route("private/pve", "enrol")
        result.replace_names(route)
        found = route.match(Frame(image, PACKAGE, 1080, 2400))
        if not found or found[0] != "dungeon":
            raise ValueError("Home menu not confirmed")
        return result

    @classmethod
    def sora(cls):
        return cls.from_home(read(ROOT / "home.png"))

    def matches(self, crop):
        h, w = self.label.shape
        band = cv.copyMakeBorder(crop, 2, 2, 2, 2, cv.BORDER_REPLICATE)
        _, best, _, (x, y) = cv.minMaxLoc(cv.matchTemplate(band, self.label, cv.TM_CCOEFF_NORMED))
        return best >= 0.916 and cv.absdiff(band[y : y + h, x : x + w], self.label).mean() < 17

    def owns(self, image):
        return self.matches(tag(image))

    def replace_names(self, route):
        # Replace every character-bearing label, including login notices.
        x, y, w, h = NAME
        fixed = np.zeros((1200, 540, 3), np.uint8)
        fixed[y : y + h, x : x + w] = cv.cvtColor(self.label, cv.COLOR_GRAY2BGR)
        normalized = cv.cvtColor(normalize(fixed), cv.COLOR_BGR2GRAY)
        xx, yy, ww, hh = [round(n * 640 / 540) for n in NAME]
        crop = normalized[yy + 1 : yy + hh - 1, xx + 1 : xx + ww - 1]
        for name, index in ROLE_PAGES.items():
            if name not in route.pages:
                continue
            rows = list(route.pages[name])
            rows[index] = crop
            route.pages[name] = tuple(rows)
            anchors = route.anchors[name].copy()
            anchors[index] = (xx + 1, yy + 1)
            route.anchors[name] = anchors
        route.identity = self
        return route
