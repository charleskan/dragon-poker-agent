import cv2 as cv
import numpy as np


def _spans(active):
    return np.flatnonzero(np.diff(np.r_[False, active, False])).reshape(-1, 2)


def _digits(band, start):
    ink = band > 0
    spans = _spans(ink.any(axis=0))
    if len(spans) < 2 or spans[-1, 1] == band.shape[1] or ink[[0, -1]].any():
        return
    left, right = spans[-1]
    y = np.flatnonzero(ink[:, left:right].any(axis=1))
    suffix = ink[y[0]:y[-1]+1, left:right]
    h, w = suffix.shape
    if not (9 <= h <= 18 and .8*h <= w <= 1.2*h and abs(spans[0, 0] - start) <= h/3):
        return
    for axis in (suffix, suffix.T):
        edges = axis.mean(axis=1)
        if min(edges[:len(edges)//4].max(), edges[-(len(edges)//4):].max()) < .7:
            return
    _, tree = cv.findContours(suffix.astype(np.uint8), cv.RETR_CCOMP, cv.CHAIN_APPROX_SIMPLE)
    if tree is None or not (tree[0, :, 3] >= 0).any() or not suffix[h//3:-h//3, w//3:-w//3].any():
        return
    if (spans[1:, 0] - spans[:-1, 1] > h/2).any():
        return
    digits = band[:, spans[0, 0]:spans[-2, 1]]
    _, _, stats, _ = cv.connectedComponentsWithStats(digits)
    if len(stats) != len(spans):
        return
    for _, top, width, height, _ in stats[1:]:
        if not (h*.2 <= width <= h and height >= h*.7 and abs(top + (height-1)/2 - y.mean()) <= h/4):
            return
    rows = np.flatnonzero(digits.any(axis=1))
    return digits[rows[0]:rows[-1]+1].copy()


def count_bands(image):
    if not isinstance(image, np.ndarray) or image.shape != (1200, 540, 3) or image.dtype != np.uint8:
        return []
    body = image[185:1098, 273:419]
    prefix = 365 - 273
    white = cv.inRange(body[:, :prefix], (140, 140, 140), (255, 255, 255))
    b, g, r = cv.split(body)
    yellow = cv.subtract(cv.min(r, g), b)
    yellow[yellow < 100] = 0
    bands = {}
    for top, end in _spans((white > 0).sum(axis=1) >= 3):
        mid = int((top + end) // 2)
        if not (8 <= end-top <= 20 and 10 <= mid < len(body)-10):
            continue
        occupied = white[top:end].any(axis=0)
        if occupied.mean() < .60 or not occupied[:9].any() or not occupied[-9:].any():
            continue
        bands[mid] = _digits(yellow[mid-10:mid+11], prefix)
    found = set()
    for mid, digits in bands.items():
        if digits is None:
            continue
        label = white[mid-8:mid+9]
        for other in bands:
            delta = abs(other - mid)
            if delta <= 72 or abs(delta - round(delta/115)*115) > 5:
                continue
            if cv.matchTemplate(white[other-10:other+11], label, cv.TM_CCOEFF_NORMED).max() >= .65:
                found.update((mid, other))
    anchors = sorted(found)
    if any(b-a <= 72 for a, b in zip(anchors, anchors[1:])):
        return []
    return [(185 + mid - 56, bands[mid]) for mid in anchors]
