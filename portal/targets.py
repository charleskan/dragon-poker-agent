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
    inferred = replace(decision, target_box=min(boxes)[1], shared=False)
    info = describe(inferred, image)
    if info.get("template") and locate(gray, info) == decision.points:
        return inferred
    return decision


def describe(decision, image):
    if not (decision.target_box or decision.intent or decision.state or decision.target):
        return {}
    info = dict(subject=decision.state, relation=decision.intent, target=decision.target)
    if not decision.target_box or decision.choice != "tap":
        return info
    x, y = decision.points
    left, top, right, bottom = decision.target_box
    if not (left <= x < right and top <= y < bottom):
        return info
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
    return cv.subtract(image, cv.blur(image, (9, 9)), dtype=cv.CV_16S)


def _decode(data):
    return cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_GRAYSCALE)


def variation(gray, info, points):
    crop = _decode(info["template"])
    h, w = crop.shape
    dx, dy = info["offset"]
    x = round(points[0]*.54 - w*dx)
    y = round(points[1]*1.2 - h*dy)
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


def _same_strokes(patch, detail, target, failures=None):
    error = cv.subtract(_detail(patch), detail)
    if target and not target.startswith("$"):
        error = cv.GaussianBlur(error, (5, 5), 0)
    residual = cv.blur(np.abs(error), (6, 6))
    limit = 20
    same = residual.max() <= limit
    if not same and failures is not None:
        failures.append(residual > limit)
    return same


def demonstrated_variation(info, prior):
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
    return match_target(gray, info)[0]


def match_target(gray, info, *, probe=None):
    matches = _matches(gray, info, probe=probe)
    first = next(matches, None)
    if first is None:
        return None, "target_missing"
    if next(matches, None) is not None:
        return None, "ambiguous"
    return first[:2]


def row_example(gray, info, point, candidates):
    target = info.get("target")
    if not target or target in ("$deck", "$sp") or not info.get("template") or locate(gray, info) != point:
        return False
    left, top, right, bottom = bounds(info, point)
    l, t, r, b = round(left*.54), round(top*1.2), round(right*.54), round(bottom*1.2)
    tap = point[0]*.54, point[1]*1.2
    for prior in candidates:
        for _, _, box in _matches(gray, prior):
            if not contains(box, tap):
                continue
            x, y, end_x, end_y = box
            for patch in (gray[t:y, l:r], gray[end_y:b, l:r], gray[t:b, l:x], gray[t:b, end_x:r]):
                if patch.size and not _same_strokes(patch, np.zeros(patch.shape, np.int16), target):
                    return True
    return False


def _matches(gray, info, *, probe=None):
    crop = _decode(info["template"])
    h, w = crop.shape
    base = cv.matchTemplate(gray[96:1176], crop, cv.TM_CCOEFF_NORMED)
    scores = base
    detail = _detail(crop)
    if info.get("variation") and min(h, w) > 8:
        strokes = cv.matchTemplate(_detail(gray[96:1176])[4:-4, 4:-4].astype(np.float32),
                                   detail[4:-4, 4:-4].astype(np.float32), cv.TM_CCORR_NORMED)
        scores = cv.max(base, strokes)
    threshold = .94
    while True:
        _, score, _, (x, y) = cv.minMaxLoc(scores)
        if score < threshold:
            return
        adaptive = base[y, x] < threshold
        scores[max(0, y-h//2):y+h//2+1, max(0, x-w//2):x+w//2+1] = -1
        y += 96
        patch = gray[y:y+h, x:x+w]
        if adaptive:
            weights = 1 / (1 + _decode(info["variation"]).astype(np.float32) / 10)
            weighted = cv.matchTemplate(patch, crop, cv.TM_CCOEFF_NORMED, mask=weights)[0, 0]
            if not np.isfinite(weighted) or weighted < threshold:
                if probe is not None:
                    probe.setdefault("failed", "weighted")
                continue
        if not _same_strokes(patch, detail, info.get("target")):
            if probe is not None:
                probe.setdefault("failed", "strokes")
            continue
        source = "adaptive" if adaptive else ""
        dx, dy = info["offset"]
        match = (round((x+w*dx)/.54), round((y+h*dy)/1.2))
        yield match, source, (x, y, x+w, y+h)
