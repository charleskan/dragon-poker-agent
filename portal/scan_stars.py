from itertools import groupby
import re

import cv2 as cv
import numpy as np

from .menus import normalize


def _star(radius):
    mask = np.zeros((23, 23), np.uint8)
    angles = np.arange(10) * np.pi / 5
    radii = np.tile([radius, radius * .41], 5)
    points = 11 + radii[:, None] * np.column_stack((np.sin(angles), -np.cos(angles)))
    return cv.fillPoly(mask, [np.rint(points).astype(np.int32)], 255)


_SHAPES = tuple(_star(size) for size in (8, 10, 11))


def _color(crop):
    b, g, r = np.median(crop.reshape(-1, 3), axis=0)
    if max(b, g, r) < 120:
        return "?"
    if r - b > 50 and g - b > 35:
        return "金"
    if max(b, g, r) - min(b, g, r) < 55:
        return "銀"
    return "?"


def badge_rows(frame):
    if frame.shape[:2] != (1200, 540):
        return []
    body = frame[142:1098]
    gray = cv.cvtColor(body, cv.COLOR_BGR2GRAY)
    scores = np.maximum.reduce([cv.matchTemplate(gray, star, cv.TM_CCOEFF_NORMED) for star in _SHAPES])
    peaks = (scores >= .60) & (scores == cv.dilate(scores, np.ones((11, 11), np.uint8)))
    ys, xs = np.nonzero(peaks)
    rows, starts = [], []
    first = 0
    while first < len(ys):
        end = np.searchsorted(ys, ys[first] + 3)
        group = first + np.argsort(xs[first:end])
        first = end
        gaps = np.diff(xs[group])
        for line in np.split(group, np.flatnonzero((gaps < 15) | (gaps > 25)) + 1):
            if len(line) < 3:
                continue
            if np.ptp(np.diff(xs[line])) > 2:
                return []
            colors = "".join(_color(body[y+9:y+14, x+8:x+15]) for x, y in zip(xs[line], ys[line]))
            if "?" in colors:
                return []
            starts.append(xs[line[0]])
            badge = "".join(f"{color}★{len(list(run))}" for color, run in groupby(colors))
            rows.append((int(np.median(ys[line])) + 153, badge))
    return rows if len(rows) > 1 and np.ptp(starts) <= 5 else []


def star_rows(frame):
    return [badge for _, badge in badge_rows(frame)]


def star_conflict(report, image):
    from .scan_cache import tier_key, tier_name

    levels = report["levels"]
    if len(levels) < 2:
        return
    names = [tier_name(level["name"]).rpartition(" ") for level in levels]
    if len({base for base, _, _ in names}) != 1 or not names[0][0]:
        return
    badges = [rank for _, _, rank in names]
    if not all(re.fullmatch(r"(?:[金銀]★[1-9][0-9]?)+", rank) for rank in badges):
        return
    rows = star_rows(normalize(image))
    if len(rows) != len(badges) or len(set(rows)) != len(rows):
        return
    wrong = [i for i, badge in enumerate(badges) if rows[i] != badge]
    if len(wrong) != 1:
        return
    index = wrong[0]
    if sum(map(int, re.findall("[0-9]+", rows[index]))) != sum(map(int, re.findall("[0-9]+", badges[index]))):
        return
    return tier_key(report, levels[index]), (report["title"].strip(), names[index][0] + " " + rows[index])
