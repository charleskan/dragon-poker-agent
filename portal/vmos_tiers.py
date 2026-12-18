"""Local V08 observations of a Special detail page and its open difficulty rows."""
import re

import cv2 as cv
import numpy as np

from drapo.linux_ocr import single_line
from drapo.registration import title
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


def detail_button(image):
    return same(feature(image[475:525, 89:451]), _COLLAB)


def detail_rows(image):
    """Read the event name separately from the slanted lettering on the red button."""
    if not detail_button(image):
        return []
    banner = image[210:238, 261:439]
    red = banner[:, :, 2].astype(np.int16) - banner[:, :, 1]
    if np.count_nonzero(red > 95) < 80:
        return []
    gray = np.uint8(np.clip(127.5 + (95 - red) * 5, 0, 255))
    answer = _read(gray, 2, 20, .75)
    if not answer:
        return []
    return [
        dict(text=answer[0], confidence=answer[1], x=261, y=210, w=178, h=28),
        dict(text="コラボダンジョンへ", confidence=1., x=89, y=475, w=362, h=50),
    ]


TIER_OFFSET = 17
FIRST_TIER = 267 + TIER_OFFSET


def difficulty_rows(image):
    """Keep titles for navigation. Only a complete, corroborated STP line prices a tier."""
    rows = []
    for y in range(FIRST_TIER, FIRST_TIER + 6 * 115, 115):
        # Locked rows have a dark title. Do not OCR their unlock requirements as a price.
        heading = image[y-2:y+18, 274:486]
        if np.count_nonzero(heading.min(axis=2) > 185) < 150:
            continue
        gray = np.uint8(np.clip(127.5 + (160 - heading[:, :, 2].astype(np.int16)) * 4, 0, 255))
        answer = _read(gray, 2.2, 12)
        if not answer:
            continue
        row = dict(text=answer[0], confidence=answer[1], x=274, y=y, w=212, h=16)
        if not title(row):
            continue
        rows.append(row)
        if price := price_row(image, y):
            rows.append(price)
    return rows


def price_row(image, y):
    """Red digits can look like a different valid STP price in grayscale."""
    band = image[y+47:y+67, 277:481, 2]
    if np.count_nonzero(band > 180) < 450:
        return
    cost = _read(255 - band, 1.8, 15)
    match = cost and re.fullmatch(r"STP最大([1-9][0-9])消費全3戦", cost[0])
    if not match:
        return
    digits = _read(255 - band[:, 81:103], 3, 15, .80)
    if digits and digits[0] == match[1]:
        return dict(text=cost[0], confidence=min(cost[1], digits[1]), x=277, y=y+49, w=204, h=16)
