"""Local V08 observations of a Special detail page and its open difficulty rows."""
from datetime import datetime, timezone
import re

import cv2 as cv
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.discovery import listing
from drapo.jev_screen import _gesture
from drapo.linux_ocr import single_line
from drapo.registration import Unrecognized, title
from .vmos_panels import feature, same


# Only the fixed public コラボダンジョンへ control, without the banner or role.
_COLLAB = (66, 65, 134, 90,
           "0a20ea689852e0b6b496b4d5b2559551f7b4cfef305bce2001984884fffe0000"
           "1510159465ad124943294b0a4daa4aae000a3010cfa430df366107580000fffe")


def _read(gray, scale, pad, minimum=.70):
    large = cv.resize(gray, None, fx=scale, fy=scale, interpolation=cv.INTER_CUBIC)
    answer = single_line(cv.copyMakeBorder(large, pad, pad, pad, pad, cv.BORDER_CONSTANT, value=255))
    if answer and answer[1] >= minimum:
        return answer


def _detail_button(image):
    """A fallback for the slanted label which page OCR sometimes misses."""
    if same(feature(image[475:525, 89:451]), _COLLAB):
        return 89, 475
    red = cv.inRange(image, (0, 0, 91), (69, 69, 255))
    solid = cv.morphologyEx(red, cv.MORPH_CLOSE, np.ones((5, 9), np.uint8))
    shapes, _ = cv.findContours(solid, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)
    for shape in shapes:
        x, y, w, h = cv.boundingRect(shape)
        if 340 <= w <= 370 and 40 <= h <= 60 and 365 <= y <= 1010:
            # Match the public control itself, never infer it from colour.
            left = x - (362 - w + 1) // 2
            top = y - (50 - h) // 2
            if 0 <= left <= 178 and same(feature(image[top:top+50, left:left+362]), _COLLAB):
                return left, top


def detail_rows(image):
    """Read the event name separately from the slanted lettering on the red button."""
    button = _detail_button(image)
    if not button:
        return []
    bx, by = button
    x, y = bx + 172, by - 265
    banner = image[y:y+28, x:x+178]
    red = banner[:, :, 2].astype(np.int16) - banner[:, :, 1]
    if np.count_nonzero(red > 95) < 80:
        return []
    gray = np.uint8(np.clip(127.5 + (95 - red) * 5, 0, 255))
    answer = _read(gray, 2, 20, .75)
    if not answer:
        return []
    return [
        dict(text=answer[0], confidence=answer[1], x=x, y=y, w=178, h=28),
        dict(text="コラボダンジョンへ", confidence=1., x=bx, y=by, w=362, h=50),
    ]


_PRICE = re.compile(r"STP最大([1-9][0-9])消費全3戦")


def without_prices(rows):
    """Only the local, independently read line may price a tier."""
    return [r for r in rows if not re.search(r"STP最大|消費全[0-9]戦", r["text"])]


def _lines(mask):
    # Isolate a line of text without using a row index or fixed row pitch.
    strokes = np.count_nonzero(mask, axis=1)
    background = np.percentile(strokes, 25)
    indices = np.flatnonzero(strokes >= max(12, 1.6 * background))
    for group in np.split(indices, np.flatnonzero(np.diff(indices) > 2) + 1):
        if 8 <= len(group) and group[-1] - group[0] < 24:
            yield int(group[0]), int(group[-1]) + 1


def _headings(image, rows):
    # Prefer whole-page title anchors. Recover omitted titles from bright
    # glyphs; a dark locked title cannot create its own price.
    anchors = [(r["x"], r["y"]) for r in rows if title(r)]
    ink = cv.inRange(image[106:1060], (186,)*3, (255,)*3)
    for top, bottom in _lines(ink):
        y = top + 106
        if any(abs(y - other) <= 10 for _, other in anchors):
            continue
        band = ink[top:bottom]
        x, _, w, h = cv.boundingRect(band)
        if 55 <= w <= 250 and np.count_nonzero(band) < .85 * w * h:
            anchors.append((x - 3, y))
    return sorted(anchors, key=lambda p: p[1])


def difficulty_rows(image, rows=()):
    """Read each visible tier independently, including partial scrolled lists."""
    found = []
    for x, y in _headings(image, rows):
        if not (0 <= x <= 328 and 106 <= y < 1060):
            continue
        if any(26 < y - r["y"] < 78 for r in found if title(r)):
            continue  # Cost text below a title is not another heading.
        heading = image[y-2:y+18, x:x+212]
        if np.count_nonzero(heading.min(axis=2) > 185) < 150:
            continue
        gray = np.uint8(np.clip(127.5 + (160 - heading[:, :, 2].astype(np.int16)) * 4, 0, 255))
        answer = _read(gray, 2.2, 12)
        if not answer:
            continue
        row = dict(text=answer[0], confidence=answer[1], x=x, y=y, w=212, h=16)
        if not title(row):
            continue
        found.append(row)
        if price := read_tier(image, row):
            found.append(price)
    return found


def read_tier(image, heading):
    """Find the red cost line below this heading and read its digits twice."""
    x, y = heading["x"] + 3, heading["y"]
    if not (0 <= x <= 336 and 106 <= y < 1030):
        return
    window = image[y+27:y+91, x:x+204, 2]
    bands = list(_lines(window > 180))
    if len(bands) != 1:
        return
    top, bottom = bands[0]
    start = y + 27 + (top + bottom - 20) // 2
    if start + 20 > 1080:
        return
    band = image[start:start+20, x:x+204, 2]
    if np.count_nonzero(band > 180) < 450:
        return
    cost = _read(255 - band, 1.8, 15)
    match = cost and _PRICE.fullmatch(cost[0])
    if not match:
        return
    digits = _read(255 - band[:, 81:103], 3, 15, .80)
    if digits and digits[0] == match[1]:
        return dict(text=cost[0], confidence=min(cost[1], digits[1]), x=x, y=y+27+top, w=204, h=16,
                    cost=int(match[1]), digits=(x+81, start, 22, 20))


def open_tiers(rows, item):
    """Pair the current screen's verified lines with a dated banner selection."""
    headings = sorted((r for r in rows if title(r)), key=lambda r: r["y"])
    names = [title(r) for r in headings]
    if not item["until"] or any(jp != item["title"] for jp, _ in names):
        return []
    levels = []
    for index, heading in enumerate(headings):
        jp, level = names[index]
        if names.count((jp, level)) != 1:
            continue
        costs = [r for r in rows if 26 < r["y"] - heading["y"] < 78
                 and abs(r["x"] - heading["x"]) <= 16 and _PRICE.fullmatch(r["text"])]
        if len(costs) != 1:
            continue
        price = costs[0]
        if any(abs(price["y"] - other["y"]) < 78 and other["y"] <= price["y"]
               for other in headings if other is not heading):
            continue
        levels.append(dict(jp=jp, level=level, row=index, until=item["until"],
                           cost=int(_PRICE.fullmatch(price["text"])[1])))
    return levels


def scroll_region(cue, rows, box):
    """Ground the swipe track on actual list content, outside the HUD and footer."""
    try:
        swipe = _gesture(Frame(None, PACKAGE, 540, 1200), box, "scroll")
    except Unrecognized:
        return False
    x, top, bottom = swipe["x"], swipe["y2"], swipe["y"]
    if not 105 <= top < bottom <= 1060:
        return False
    if cue == "event_list":
        banners = listing(rows, datetime.now(timezone.utc))
        bounds = (item["bounds"] for item in banners if "bounds" in item)
        return any(left <= x <= right and top <= (y1+y2)/2 <= bottom for left, y1, right, y2 in bounds)
    return cue == "difficulty" and any(
        title(r) and r["x"] <= x <= r["x"] + r["w"] and top <= r["y"] <= bottom for r in rows)
