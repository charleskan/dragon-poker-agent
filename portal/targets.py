"""Locate the label demonstrated by an agent, in the normalized menu viewport."""
from dataclasses import replace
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


def infer_button(decision, image):
    """Recover a private control when describe() could not extract a template."""
    if decision.target.startswith("$"):
        return decision
    x, y = decision.points
    gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    contours, _ = cv.findContours(cv.Canny(gray, 60, 150), cv.RETR_LIST, cv.CHAIN_APPROX_SIMPLE)
    boxes = []
    for contour in contours:
        left, top, width, height = cv.boundingRect(contour)
        if not (width >= 2 * height and height >= 24 and top >= 96 and top + height <= 1176):
            continue
        if not (left <= x*.54 < left+width and top <= y*1.2 < top+height):
            continue
        if cv.contourArea(contour) >= .9 * width * height:
            boxes.append((width * height, (round(left/.54), round(top/1.2),
                                           round((left+width)/.54), round((top+height)/1.2))))
    if not boxes:
        return decision
    # The model did not specify which pixels were public. Keep this crop private.
    inferred = replace(decision, target_box=min(boxes)[1], shared=False)
    info = describe(inferred, image)
    if info.get("template") and locate(gray, info) == decision.points:
        return inferred
    return decision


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
    # A box around a bottom control may extend into the masked footer.
    # Learn only the visible part, with the offset relative to that crop.
    bottom = min(bottom, 980)
    if y >= bottom:
        return info
    l, r = round(left * .54), round(right * .54)
    t, b = round(top * 1.2), round(bottom * 1.2)
    if r <= l or b <= t or t < 96 or b - t > 540:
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


def _decode(data):
    return cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_GRAYSCALE)


def variation(gray, info, points):
    """Prepare an aligned deviation map. Commit only after the gesture succeeds."""
    crop = _decode(info["template"])
    h, w = crop.shape
    dx, dy = info["offset"]
    x = round(points[0]*.54 - w*dx)
    y = round(points[1]*1.2 - h*dy)
    # Vertical coordinates are rounded to thousandths at the device boundary.
    top = max(y-1, 96)
    strip = gray[top:min(y+h+1, 1176), x:x+w]
    y = top + cv.minMaxLoc(cv.matchTemplate(strip, crop, cv.TM_CCOEFF_NORMED))[3][1]
    return _variation(crop, gray[y:y+h, x:x+w], info)


def _variation(crop, sample, info):
    delta = cv.blur(cv.absdiff(sample, crop), (9, 9))
    if info.get("variation"):
        delta = cv.addWeighted(_decode(info["variation"]), .75, delta, .25, 0)
    if not np.ptp(delta):
        return b""
    return cv.imencode(".png", delta)[1].tobytes()


def _same_strokes(patch, detail, target):
    error = cv.subtract(_detail(patch), detail)
    if target and not target.startswith("$"):
        # Resampling moves contrast between adjacent pixels on a stroke. Cancel
        # opposite residuals before measuring error only for named controls.
        error = cv.GaussianBlur(error, (5, 5), 0)
    return cv.blur(np.abs(error), (6, 6)).max() <= 20


def demonstrated_variation(info, prior):
    """Align a new confirmed crop inside an earlier demonstration by its strokes."""
    crop, sample = _decode(info["template"]), _decode(prior["template"])
    h, w = crop.shape
    if h > sample.shape[0] or w > sample.shape[1]:
        return None
    detail = _detail(crop)
    if crop.shape != sample.shape:
        scores = cv.matchTemplate(_detail(sample).astype(np.float32), detail.astype(np.float32),
                                  cv.TM_CCORR_NORMED)
        x, y = cv.minMaxLoc(scores)[3]
        sample = sample[y:y+h, x:x+w]
    if _same_strokes(sample, detail, info.get("target")):
        return _variation(crop, sample, info)


def bounds(edge, point):
    h, w = _decode(edge["template"]).shape
    x, y = point
    dx, dy = edge["offset"]
    return (x - w*dx/.54, y - h*dy/1.2, x + w*(1-dx)/.54, y + h*(1-dy)/1.2)


def contains(box, tap):
    left, top, right, bottom = box
    return left <= tap[0] < right and top <= tap[1] < bottom


def common_taps(matches):
    """Keep demonstrated taps supported by every live crop of the same target."""
    if len({edge.get("bound", "") for edge, _ in matches}) != 1:
        return set()
    labels = {edge["target"] for edge, _ in matches}
    if len(labels) > 1 and any(label.startswith("$") for label in labels):
        return set()
    points = {point for _, point in matches}
    if len(points) == 1:
        return points
    if not all(labels):
        return set()
    boxes = [bounds(edge, point) for edge, point in matches]
    shared = {p for p in points if all(contains(box, p) for box in boxes)}
    return shared if len(labels) == 1 or shared == points else set()


def locate(gray, info):
    """Return the demonstrated tap only when exactly one candidate matches the label."""
    return match_target(gray, info)[0]


def match_target(gray, info):
    """Distinguish absent labels from multiple equally valid locations."""
    crop = _decode(info["template"])
    h, w = crop.shape
    base = cv.matchTemplate(gray[96:1176], crop, cv.TM_CCOEFF_NORMED)
    scores = base
    detail = _detail(crop)
    if info.get("variation") and min(h, w) > 8:
        # Soft weights suppress animation. The unweighted stroke check below
        # still compares every digit. Consider both sets of peaks for ambiguity.
        # Find candidate locations cheaply via strokes, then apply the more
        # expensive weighted correlation just to those aligned patches. The
        # four-pixel border has different neighbours in the 9x9 detail filter.
        strokes = cv.matchTemplate(_detail(gray[96:1176])[4:-4, 4:-4].astype(np.float32),
                                   detail[4:-4, 4:-4].astype(np.float32), cv.TM_CCORR_NORMED)
        scores = cv.max(base, strokes)
    source = ""
    match = None
    # A single digit can change the meaning of a row without changing its overall score.
    # Check all plausible rows for that local difference before deciding ambiguity.
    while True:
        _, score, _, (x, y) = cv.minMaxLoc(scores)
        if score < .94:
            return (match, source) if match else (None, "target_missing")
        adaptive = base[y, x] < .94
        scores[max(0, y-h//2):y+h//2+1, max(0, x-w//2):x+w//2+1] = -1
        y += 96
        patch = gray[y:y+h, x:x+w]
        if adaptive:
            weights = 1 / (1 + _decode(info["variation"]).astype(np.float32) / 10)
            weighted = cv.matchTemplate(patch, crop, cv.TM_CCOEFF_NORMED, mask=weights)[0, 0]
            if not np.isfinite(weighted) or weighted < .94:
                continue
        if not _same_strokes(patch, detail, info.get("target")):
            continue
        if match is not None:
            return None, "ambiguous"
        source = "adaptive" if adaptive else ""
        dx, dy = info["offset"]
        match = (round((x+w*dx)/.54), round((y+h*dy)/1.2))
