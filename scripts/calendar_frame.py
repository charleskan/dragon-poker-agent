import re
import subprocess

import cv2 as cv
import numpy as np

from drapo.registration import clean
from portal.menus import normalize
from portal.transfer_screen import rectangles
from portal.vmos_hud import evidence_balance, read_stats
from portal.vmos_panels import BOXES, _login_risk, calendar_digest, crop, feature, patterns, same, seen


_GAUGES = (("HP", 40, 63), ("EXP", 61, 82), ("STP", 80, 100))
_LABEL = re.compile(r"(?<![A-Z])(?:HP|EXP|STP)(?![A-Z])")
_DAY = re.compile(r"[0-9]+日目")
_TAP = re.compile(r"TAP!?SCREEN!?", re.I)


def _tokens(read, image, scale=1, interpolation=cv.INTER_LINEAR):
    if scale != 1:
        image = cv.resize(image, None, fx=scale, fy=scale, interpolation=interpolation)
    rows = [dict(row, text=clean(row["text"])) for row in read(image)]
    text = "".join(row["text"] for row in rows)
    if _login_risk(rows, text, text):
        raise ValueError
    return rows, text


def _clear(row):
    value = row["confidence"]
    return type(value) in (float, int) and .5 <= value <= 1


def bright_control(image, read):
    region = crop(normalize(image), BOXES["bonus"][0])
    for scale in (3, 6):
        key, text = _tokens(read, region, scale)
        if len(key) != 1 or not _TAP.fullmatch(text):
            return False
        if _clear(key[0]):
            return True
    return False


def _gauges(im, read):
    if evidence_balance(im, read_stats(im)) is None:
        return False
    for scale in (3, 6):
        if not _tokens(read, im[40:100, 137:446], scale, cv.INTER_CUBIC)[1]:
            return False
        for label, top, bottom in _GAUGES:
            rows, _ = _tokens(read, im[top:bottom, 137:446], scale, cv.INTER_CUBIC)
            clear = [r["text"].upper() for r in rows if _clear(r)]
            if {word for part in clear for word in _LABEL.findall(part)} != {label}:
                return False
            if label == "EXP" and not any(re.search("[0-9]", part) for part in clear):
                return False
    return True


def classify(image, nonce: str, read):
    if (not isinstance(image, np.ndarray) or image.dtype != np.uint8 or not image.size
            or not isinstance(nonce, str) or not nonce or not nonce.isascii()):
        return None
    try:
        im = normalize(image)
        if (rectangles(im) or any(seen(im, k) for k in
                                  ("title", "download", "depart", "depart_414", "reward", "ticket", "notice"))
                or not same(feature(crop(im, BOXES["bonus"][2])), patterns()["bonus"][2])):
            return None
        rows, _ = _tokens(read, im)
        days = [r for r in rows if _clear(r) and "ログイン" in r["text"] and _DAY.search(r["text"])]
        gifts = [r for r in rows if _clear(r) and re.search("ボーナス.{0,9}プレゼント", r["text"])]
        if len(days) != 1 or len(gifts) != 1 or days[0]["y"]+days[0]["h"] > gifts[0]["y"]:
            return None
        if any(re.search("TAP|SCREEN", r["text"], re.I) and not
               (288 <= r["x"]+r["w"]/2 < 522 and 680 <= r["y"]+r["h"]/2 < 759) for r in rows):
            return None
        _, panel = _tokens(read, im[398:682, 30:510], 3)
        _, hud = _tokens(read, im[:100], 3)
        lit = bright_control(im, read)
        day, = _DAY.findall(days[0]["text"])
        if (not hud or day not in _DAY.findall(panel)
                or not all(k in panel for k in ("ログイン", "ボーナス", "プレゼント")) or not _gauges(im, read)):
            return None
        return calendar_digest(im, nonce, gauges=True), lit
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError, cv.error):
        return None
