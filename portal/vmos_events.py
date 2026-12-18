"""Read visible Special banners in the V08 viewport. No taps or game-specific names."""
from itertools import islice
import re

import cv2 as cv
import numpy as np

from drapo.linux_ocr import single_line
from drapo.registration import DATE


def _date_bands(image):
    # White text centred below the banner, with a dark margin on both sides.
    mask = cv.inRange(image, (156,)*3, (255,)*3)
    line = np.flatnonzero(np.count_nonzero(mask[270:1020, 93:447], axis=1) > 21)
    for run in np.split(line, np.flatnonzero(np.diff(line) > 2)+1):
        if not 9 <= len(run) <= 20:
            continue
        y = int(run[0]) + 270
        h = int(run[-1] - run[0]) + 1
        x, _, width, _ = cv.boundingRect(mask[y:y+h, 93:447])
        x += 93
        if 185 <= width <= 306 and abs(x + width/2 - 270) <= 12:
            yield x, y, width, h


def banner_layout(image):
    """Two centred lines of lettering under banners, without reading the text."""
    lines = 0
    for x, y, w, h in _date_bands(image):
        # A solid separator has no gaps between glyphs.
        ink = image[y:y+h, x:x+w].min(axis=2) >= 156
        if not ink.any(axis=0).all():
            lines += 1
            if lines == 2:
                return True
    return False


def _caption(image, y):
    # Some collaboration banners use red letters with a white outline.
    # Follow the line of text instead of assuming the banner never moves.
    roi = image[y-80:y-35, 112:428]
    ink = 255 - roi[:, :, 1]
    ink[roi[:, :, 2] < 180] = 0
    scores = np.convolve((ink > 110).sum(axis=1), np.ones(17), "valid")
    i = int(scores.argmax())
    if scores[i] < 220:
        return
    band = cv.resize(ink[max(0, i-3):i+22], None, fx=4, fy=4, interpolation=cv.INTER_CUBIC)
    gray = cv.threshold(band, 110, 255, cv.THRESH_BINARY_INV)[1]
    answer = single_line(cv.copyMakeBorder(gray, 16, 16, 16, 16, cv.BORDER_CONSTANT, value=255))
    if answer and answer[1] >= .75 and re.search(r"ダンジョン.{2,23}$", answer[0]):
        return dict(text=answer[0], confidence=answer[1], x=112, y=y-80+i, w=316, h=17)


def banner_rows(image):
    """Recover whole printed dates locally. Never infer an expiry or title from fragments."""
    result = []
    for x, y, w, h in islice(_date_bands(image), 5):
        gray = cv.inRange(image[y-3:y+h+4, 113:427], (166,)*3, (255,)*3)
        answer = single_line(cv.resize(255-gray, None, fx=3, fy=3, interpolation=cv.INTER_CUBIC))
        if not answer or answer[1] < .70 or not DATE.fullmatch(answer[0].rstrip("!")):
            continue
        result.append(dict(text=answer[0], confidence=answer[1], x=x, y=y, w=w, h=h))
        if caption := _caption(image, y):
            result.append(caption)
    return result
