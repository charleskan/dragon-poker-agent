import re

import cv2 as cv
import numpy as np

from .menus import normalize

_SYMBOLS = "0123456789/"
_PATTERNS = np.array([[int(cell) for cell in row if cell != " "] for row in (
    "39993 77077 94049 94049 94049 77077 39993",
    "89999 55999 00599 00599 00599 00599 00499",
    "39993 77069 01079 03692 28610 78000 99999",
    "39993 76069 01379 04994 00069 96079 49993",
    "00394 01994 17594 68294 99798 23396 00084",
    "79999 86021 86651 86579 20057 76079 59993",
    "39993 68046 94432 99686 94039 68069 39993",
    "99999 16087 00184 00550 01820 02700 04800",
    "39993 86078 76367 39893 93039 96069 39993",
    "39993 96086 93049 68699 23449 64086 39993",
    "00079 00292 00870 04940 07800 29200 97000",
)], np.uint8).reshape(-1, 5)


def _row(gray, threshold, icon_width):
    boxes = cv.connectedComponentsWithStats(np.uint8(gray >= threshold))[2][1:]
    text = ""
    previous = None
    for x, y, w, h, area in sorted(boxes.tolist()):
        if area < 5 or (x + w <= icon_width and h < 11):
            continue
        if not (4 <= w <= 11 and 11 <= h <= 16 and x > 0 and x + w < gray.shape[1]):
            return ""
        middle = x + w / 2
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


def left_stp(im):
    return (im[85:95, 183:275].min(axis=2) > 145).sum() >= 75


def _stp_ink(strip):
    bg = np.percentile(strip, 40, axis=1, keepdims=True)
    return np.clip((strip - bg) * 255 / np.maximum(15, 185 - bg), 0, 255).astype(np.uint8)


def _stp_votes(ink):
    readings = [_row(ink, t, 0) for t in (145, 165, 180, 190, 200)]
    return [text for text in readings if text]


def left_stp_rows(im):
    return _stp_votes(_stp_ink(im[82:97, 182:294, 1]))


def parse_balance(rows, *, minimum):
    if len(rows) >= minimum and len(set(rows)) == 1 and re.fullmatch(
            r"(0|[1-9][0-9]{0,3})/[1-9][0-9]{1,3}", rows[0]):
        return tuple(map(int, rows[0].split("/")))


def evidence_balance(image, stats):
    if "stp" in stats or "capacity" in stats:
        value, cap = stats.get("stp"), stats.get("capacity")
        if type(value) is int and type(cap) is int and 0 <= value <= cap and 10 <= cap <= 9999:
            return value, cap
        return None
    im = normalize(image)
    if not left_stp(im):
        return None
    strip = im[82:97, 182:294]
    views = {}
    for channel in (strip[:, :, 1], strip[:, :, 0], strip.min(axis=2)):
        ink = _stp_ink(channel)
        key = ink.tobytes()
        if key not in views:
            views[key] = _stp_votes(ink)
    if sum(len(votes) >= 2 for votes in views.values()) < 2:
        return None
    result = parse_balance([v for votes in views.values() for v in votes], minimum=4)
    return result if result and result[0] <= result[1] else None


def menu_header(stats, indicators):
    balance = 0 <= stats.get("stp", -1) <= stats.get("capacity", -1) and stats.get("capacity", 0) > 0
    return (balance or {"level", "bag", "stones"} <= stats.keys()) and not battle_hud(indicators)


def battle_hud(indicators):
    return indicators.get("sp_label", 1) >= .90 or indicators.get("cpu_seats") != 0


def read_stats(image):
    im = normalize(image)
    out = {}
    level = _read(im[63:80, 38:126])
    if re.fullmatch(r"[1-9][0-9]{0,3}", level):
        out["level"] = int(level)
    bag = _read(im[79:98, 8:136], icon_width=30)
    if re.fullmatch(r"(0|[1-9][0-9]{0,4})/[1-9][0-9]{0,4}", bag):
        used, limit = map(int, bag.split("/"))
        if used <= limit:
            out.update(bag=used, bagLimit=limit)
    totals = {_read(im[63:80, 447:534]), _read(im[786:805, 460:523])} - {""}
    if len(totals) == 1:
        stones = totals.pop()
        if re.fullmatch(r"0|[1-9][0-9]{0,7}", stones):
            out["stones"] = int(stones)
    if left_stp(im):
        balance = parse_balance(left_stp_rows(im), minimum=2)
        if balance:
            out["stp"], out["capacity"] = balance
    return out
