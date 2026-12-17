"""Layout checks for the dedicated HK Android 13 V08 (720x1600, normalized to 540x1200).

Only non-personal button and heading fingerprints are packaged. No character,
balance, account, party, card or full screenshot is part of the calibration.
"""
from functools import lru_cache
import json
from pathlib import Path
import re
import subprocess

import cv2 as cv
import numpy as np

from drapo.stamina import recognize
from .menus import normalize
from .vmos_hud import left_stp, left_stp_rows, parse_balance

# Each cue needs every region, in the same frame. Regions on either side of a
# changing banner/number deliberately exclude the dynamic content.
BOXES = {
    "home": ((20, 950, 146, 39), (198, 939, 140, 46), (190, 1130, 66, 33)),
    "everyone": ((125, 288, 267, 40), (108, 421, 305, 39), (53, 557, 412, 43)),
    "areas": ((280, 118, 176, 51), (51, 209, 158, 35), (67, 670, 127, 25)),
    "beginner": ((270, 1026, 103, 21), (270, 1048, 82, 25)),
    "stage": ((270, 201, 111, 48), (273, 273, 154, 22), (273, 273, 33, 22),
              (334, 321, 143, 24), (368, 322, 14, 21)),
    "depart": ((178, 164, 183, 28), (356, 651, 108, 52), (207, 206, 126, 26), (222, 655, 102, 48)),
    # 4.14.0 confirmation sits 8 px higher. Require both grassland
    # headings, OK, deck selection, Cancel and the monster-list caption.
    "depart_414": ((178, 156, 183, 28), (356, 643, 108, 52), (207, 198, 126, 26),
                   (222, 647, 102, 48), (85, 645, 103, 49), (154, 478, 138, 22)),
    "clear": ((61, 422, 419, 44), (174, 422, 163, 44)),
    "results": ((34, 156, 99, 22), (165, 1100, 208, 47), (266, 529, 138, 24)),
    "title": ((272, 670, 189, 24), (86, 580, 327, 84)),
    "bonus": ((305, 715, 184, 31), (44, 140, 449, 47), (160, 215, 143, 31)),
    "reward": ((73, 418, 390, 61), (155, 516, 206, 92), (155, 618, 201, 90), (149, 759, 235, 83)),
    "ticket": ((80, 515, 379, 25), (90, 461, 345, 48), (155, 565, 241, 86),
               (251, 622, 47, 26), (150, 708, 231, 83)),
    "notice": ((118, 391, 291, 111), (120, 668, 277, 129), (473, 353, 42, 41)),
    "reminder": ((180, 520, 178, 23), (138, 559, 267, 88), (219, 656, 108, 51)),
    "milestone": ((225, 520, 90, 25), (152, 570, 235, 65), (220, 657, 104, 49)),
}
# The title, blue Cancel, red OK and three lines of the game data prompt
# move together. No region contains the file size, unit or surrounding row.
_DOWNLOAD_CONTROLS = ((208, 438, 133, 23), (127, 624, 111, 48), (299, 622, 103, 49))
_DOWNLOAD_LINES = ((134, 484, 270, 25), (134, 509, 270, 23), (134, 532, 270, 29))
# The download button is located relative to the observed heading.
BUTTONS = {"title": (250, 622), "download": None, "bonus": (397, 730), "reward": (266, 800),
           "ticket": (265, 749), "notice": (494, 373), "reminder": (273, 681), "milestone": (272, 682)}


def crop(im, box):
    x, y, w, h = box
    return im[y:y+h, x:x+w]


def feature(region):
    """Directional differences plus brightness and contrast. No recoverable label pixels."""
    gray = cv.cvtColor(region, cv.COLOR_BGR2GRAY)
    small = cv.resize(gray, (17, 9), interpolation=cv.INTER_AREA).astype(np.int16)
    edge = np.concatenate((np.diff(small, axis=1)[:-1], np.diff(small, axis=0)[:, :-1]))
    bits = np.packbits(np.stack((edge > 7, edge < -7))).tobytes().hex()
    return [*map(round, cv.mean(region)[:3]), round(gray.std()), bits]


@lru_cache(maxsize=1)
def patterns():
    return json.loads((Path(__file__).resolve().parents[1] / "model/vmos_labels.json").read_text())


def same(a, b):
    return (max(abs(a[i] - b[i]) for i in range(4)) < 13 and
            (int(a[4], 16) ^ int(b[4], 16)).bit_count() <= 34)


def _download_heading(im):
    # Locate the bright lettering on the dark red header. Extra lettering or
    # an obscured header changes the bounds and invalidates the alignment.
    window = crop(im, (212, 424, 116, 51))
    return cv.boundingRect(cv.inRange(window, (221,)*3, (255,)*3))


def _ink_profile(region, threshold):
    # White strokes survive the animated backdrop. Keep only the number
    # of stroke pixels in each row and column, never a copy of the glyphs.
    mask = cv.inRange(region, (threshold,)*3, (255,)*3)
    return np.concatenate([np.count_nonzero(mask, axis=axis) for axis in (0, 1)])


def download_reference(im):
    """Calibrate a reviewed, normalized panel at the original alignment."""
    return dict(heading=_download_heading(im),
                controls=[feature(crop(im, box)) for box in _DOWNLOAD_CONTROLS],
                text=[_ink_profile(crop(im, box), 221 if i < 3 else 251).tolist()
                      for i, box in enumerate(_DOWNLOAD_CONTROLS + _DOWNLOAD_LINES)])


def download_point(im):
    """Return the verified OK centre on a 540 × 1200 frame, or no action."""
    if im.shape != (1200, 540, 3) or im.dtype != np.uint8:
        return None
    ref = patterns()["download"]
    x, y, width, height = _download_heading(im)
    left, top, w, h = ref["heading"]
    dx, dy = x - left, y - top
    if (width, height) != (w, h) or abs(dx) > 16 or abs(dy) > 16:
        return None
    for i, (x, y, w, h) in enumerate(_DOWNLOAD_CONTROLS + _DOWNLOAD_LINES):
        region = crop(im, (x + dx, y + dy, w, h))
        if i < 3 and not same(feature(region), ref["controls"][i]):
            return None
        expected = ref["text"][i]
        profile = _ink_profile(region, 221 if i < 3 else 251)
        if np.abs(profile - expected).sum() > .01 * sum(expected):
            return None
    x, y, w, h = _DOWNLOAD_CONTROLS[-1]
    return x + w // 2 + dx, y + (h + 1) // 2 + dy


def seen(im, name):
    if im.shape != (1200, 540, 3):
        return False
    if name == "download":
        return download_point(im) is not None
    boxes, expected = BOXES[name], patterns()[name]
    if not boxes or len(boxes) != len(expected):
        return False
    for box, ref in zip(boxes, expected):
        if same(feature(crop(im, box)), ref):
            continue
        # The red adventure label shifts 4 px to the right after cancelling
        # a departure. The other two anchors and stage cost stay fixed.
        if name == "areas" and box == boxes[1] and same(feature(crop(im, (55, 209, 158, 35))), ref):
            continue
        return False
    return True


def name_strip(image):
    return normalize(image)[43:63, 18:126]


def header_image(image):
    """Keep only the fields read by game.header in its 540 x 1200 coordinate space."""
    im = normalize(image)
    aligned = np.zeros_like(im)
    aligned[:100] = im[9:109]
    aligned[35:55, 18:126] = name_strip(im)
    aligned[414:462, 303:403] = im[414:462, 303:403]  # power
    aligned[757:815, 452:531] = im[772:830, 452:531]  # V08 stone totals sit 15px lower
    return aligned


def _reward_digits(part, threshold):
    # The left total is white. The new total is yellow. Isolate one row
    # and read it without sharing any game pixels with a remote service.
    mask = np.uint8(part >= threshold) * 255
    x, y, w, h = cv.boundingRect(mask)
    if w < 5 or not 8 <= h <= 16:
        return None
    large = cv.resize(255-mask[y:y+h, x:x+w], None, fx=6, fy=6, interpolation=cv.INTER_CUBIC)
    data = cv.copyMakeBorder(large, 32, 32, 32, 32, cv.BORDER_CONSTANT, value=255)
    try:
        reply = subprocess.run(["/usr/bin/tesseract", "stdin", "stdout", "-l", "eng", "--psm", "7",
                                "-c", "tessedit_char_whitelist=0123456789"],
                               input=cv.imencode(".png", data)[1].tobytes(), capture_output=True,
                               timeout=2, check=True, env={"PATH": "/usr/bin:/bin", "OMP_THREAD_LIMIT": "1"})
    except (OSError, subprocess.SubprocessError):
        return None
    raw = reply.stdout.strip()
    return int(raw) if re.fullmatch(rb"(0|[1-9][0-9]{0,10})", raw) else None


def grass_rewards(im):
    """Require the exact pair of earned rewards verified against the stage counter."""
    if not seen(im, "results"):
        return False
    fields = (im[557:584, 339:414, 0], im[557:584, 441:510, 1],
              im[589:616, 59:184, 0], im[589:616, 209:346, 1])
    totals = []
    for field in fields:
        low = _reward_digits(field, 160)
        if low is None or low != _reward_digits(field, 180):
            return False
        totals.append(low)
    xp, new_xp, gold, new_gold = totals
    return new_xp - xp == 9 and new_gold - gold == 225


def fraction(image):
    """Use multiple reads on the actual STP strip. Never infer a balance from a full bar."""
    im = normalize(image)
    if left_stp(im):
        # A stage balance needs three matching reads. Never let OCR override
        # a partial or conflicting result from the digit matcher.
        rows = left_stp_rows(im)
        if rows:
            return parse_balance(rows, minimum=3)
        # Subtract the horizontal gradient before reading pale pink text
        # from ADB screenshots or H.264. The bevel varies by scan line.
        part = im[81:98, 183:294, 1]
        bg = np.percentile(part, 20, axis=1, keepdims=True)
        masks = []
        for weight in (.45, .50, .60):
            mask = np.uint8(part >= np.clip(bg + (178 - bg) * weight, 105, 166)) * 255
            mask[:2] = mask[15:] = mask[:, :1] = 0
            masks.append(mask)
    else:
        aligned = header_image(im)
        value = recognize(aligned)
        if value:
            return value
        part = aligned[72:89, 280:394].min(axis=2)
        masks = [np.uint8(part >= threshold) * 255 for threshold in (158, 160, 163)]
    found = []
    for mask in masks:
        x, y, w, h = cv.boundingRect(mask)
        if not (38 <= w <= 110 and 11 <= h <= 16):
            continue
        large = cv.resize(255-mask[y:y+h, x:x+w], None, fx=7, fy=7, interpolation=cv.INTER_CUBIC)
        data = cv.copyMakeBorder(large, 35, 35, 35, 35, cv.BORDER_CONSTANT, value=255)
        try:
            reply = subprocess.run(["/usr/bin/tesseract", "stdin", "stdout", "-l", "eng", "--psm", "8",
                                    "-c", "tessedit_char_whitelist=0123456789/"],
                                   input=cv.imencode(".png", data)[1].tobytes(), capture_output=True, timeout=3,
                                   check=True, env={"PATH": "/usr/bin:/bin", "OMP_THREAD_LIMIT": "1"})
        except (OSError, subprocess.SubprocessError):
            return None
        match = re.fullmatch(rb"(0|[1-9]\d{0,3})/([1-9]\d{1,3})", reply.stdout.strip())
        if match:
            found.append(tuple(map(int, match.groups())))
    return found[0] if len(found) == 3 and len(set(found)) == 1 else None
