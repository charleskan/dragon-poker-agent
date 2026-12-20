"""Locate the label demonstrated by an agent, in the normalized menu viewport."""
from hashlib import sha256

import cv2 as cv
import numpy as np


def digest(text):
    return sha256(text.encode()).hexdigest()


def binding(target, quest):
    if target == "$event":
        return digest(target + quest.jp)
    if target == "$difficulty":
        return digest(target + quest.difficulty)
    return "" if target.startswith("$") or not target else "common"


def describe(decision, image):
    """Keep only a masked grayscale target, never the entire screenshot."""
    if not (decision.target_box or decision.intent or decision.state or decision.target):
        return {}
    info = dict(subject=decision.state, relation=decision.intent, target=decision.target)
    if not decision.target_box or decision.choice != "tap":
        return info
    x, y = decision.points
    left, top, right, bottom = decision.target_box
    if not (left <= x < right and top <= y < bottom):
        return info
    l, r = round(left * .54), round(right * .54)
    t, b = round(top * 1.2), round(bottom * 1.2)
    if r <= l or b <= t or t < 96 or b > 1176 or b - t > 540:
        return info
    crop = cv.cvtColor(image[t:b, l:r], cv.COLOR_BGR2GRAY)
    if not np.ptp(crop):
        return info
    info.update(template=cv.imencode(".png", crop)[1].tobytes(),
                offset=[(x*.54-l)/(r-l), (y*1.2-t)/(b-t)])
    return info


def _detail(image):
    # Remove smooth background variation while preserving small strokes and digits.
    return cv.subtract(image, cv.blur(image, (9, 9)), dtype=cv.CV_16S)


def locate(gray, info):
    """Return the demonstrated tap only when exactly one candidate matches the label."""
    return match_target(gray, info)[0]


def match_target(gray, info):
    """Distinguish absent labels from multiple equally valid locations."""
    crop = cv.imdecode(np.frombuffer(info["template"], np.uint8), cv.IMREAD_GRAYSCALE)
    h, w = crop.shape
    scores = cv.matchTemplate(gray[96:1176], crop, cv.TM_CCOEFF_NORMED)
    detail = _detail(crop)
    match = None
    # A single digit can change the meaning of a row without changing its overall score.
    # Check all plausible rows for that local difference before deciding ambiguity.
    while True:
        _, score, _, (x, y) = cv.minMaxLoc(scores)
        if score < .94:
            return (match, "") if match else (None, "target_missing")
        scores[max(0, y-h//2):y+h//2+1, max(0, x-w//2):x+w//2+1] = -1
        y += 96
        error = cv.absdiff(_detail(gray[y:y+h, x:x+w]), detail)
        if cv.blur(error, (6, 6)).max() > 20:
            continue
        if match is not None:
            return None, "ambiguous"
        dx, dy = info["offset"]
        match = (round((x+w*dx)/.54), round((y+h*dy)/1.2))
