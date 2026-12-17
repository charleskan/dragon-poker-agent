"""Read optional numbers on a verified VMOS home frame, without running OCR processes."""
import re

import cv2 as cv
import numpy as np

from .menus import normalize
from .vmos_panels import left_stp

# Approximate stroke densities (0–9) on a 5 × 7 grid for the HUD font.
# Match contrast so decoded video and screenshots can share these.
_SYMBOLS = "0123456789/"
_PATTERNS = np.array([[int(cell) for cell in row if cell != " "] for row in (
    "39993 77077 94049 94049 94049 77077 39993",  # 0
    "89999 55999 00599 00599 00599 00599 00499",
    "39993 77069 01079 03692 28610 78000 99999",
    "39993 76069 01379 04994 00069 96079 49993",
    "00394 01994 17594 68294 99798 23396 00084",
    "79999 86021 86651 86579 20057 76079 59993",
    "39993 68046 94432 99686 94039 68069 39993",
    "99999 16087 00184 00550 01820 02700 04800",
    "39993 86078 76367 39893 93039 96069 39993",
    "39993 96086 93049 68699 23449 64086 39993",
    "00079 00292 00870 04940 07800 29200 97000",  # /
)], np.uint8).reshape(-1, 5)


def _row(gray, threshold, icon_width):
    boxes = cv.connectedComponentsWithStats(np.uint8(gray >= threshold))[2][1:]
    text = ""
    previous = None
    for x, y, w, h, area in sorted(boxes.tolist()):
        if area < 5 or (x + w <= icon_width and h < 11):
            continue
        # Reject a partial or merged glyph instead of dropping a digit.
        if not (4 <= w <= 11 and 11 <= h <= 16 and x > 0 and x + w < gray.shape[1]):
            return ""
        middle = x + w / 2
        # A narrow 1 can sit 6.5 px from its neighbour in a compressed count.
        # The slash can be followed by extra space before a short limit.
        if previous is not None and not text.endswith("/") and not 6 <= middle - previous <= 14:
            return ""
        small = cv.resize(gray[y:y+h, x:x+w], (5, 7), interpolation=cv.INTER_AREA)
        scores = cv.matchTemplate(_PATTERNS, small, cv.TM_CCOEFF_NORMED)[::7, 0]
        second, best = scores.argsort()[-2:]
        if scores[best] < .66 or scores[best] - scores[second] < .045:
            return ""
        text += _SYMBOLS[best]
        previous = middle
    return text


def _read(region, icon_width=0):
    gray = region.min(axis=2) if region.ndim == 3 else region
    readings = [_row(gray, t, icon_width) for t in (145, 165, 180, 190)]
    readings = [s for s in readings if s]
    return readings[0] if len(readings) >= 2 and len(set(readings)) == 1 else ""


def read_stats(image):
    """Return only visible values. All coordinates are on the raw V08 layout."""
    im = normalize(image)
    out = {}
    level = _read(im[63:80, 38:126])
    if re.fullmatch(r"[1-9][0-9]{0,3}", level):
        out["level"] = int(level)
    # Keep the leading digit of long fractions. Ignore the short strokes
    # of the card icon at x=8..37 only where no full digit is visible.
    # Four-digit limits extend to x=132. The STP label starts at x=137.
    bag = _read(im[79:98, 8:136], icon_width=30)
    if re.fullmatch(r"(0|[1-9][0-9]{0,4})/[1-9][0-9]{0,4}", bag):
        used, limit = map(int, bag.split("/"))
        if used <= limit:
            out.update(bag=used, bagLimit=limit)
    # The lower total starts near y=789 on V08. Paid stones start at y=808.
    totals = {_read(im[63:80, 447:534]), _read(im[786:805, 460:523])} - {""}
    if len(totals) == 1:
        stones = totals.pop()
        if re.fullmatch(r"0|[1-9][0-9]{0,7}", stones):
            out["stones"] = int(stones)
    if left_stp(im):
        # The glossy pink bar can join every glyph on a bright scan line.
        # Normalize each row against its background before matching digits.
        strip = im[82:97, 182:294, 1]
        bg = np.percentile(strip, 40, axis=1, keepdims=True)
        ink = np.clip((strip - bg) * 255 / np.maximum(15, 185 - bg), 0, 255)
        balance = _read(ink.astype(np.uint8))
        if re.fullmatch(r"(0|[1-9][0-9]{0,3})/[1-9][0-9]{1,3}", balance):
            out["stp"], out["capacity"] = map(int, balance.split("/"))
    return out
