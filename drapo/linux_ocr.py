import subprocess
from collections import defaultdict

import cv2 as cv


def lines(tsv, width, height, *, preserve_number_boundaries=False, mark_words=False):
    groups = defaultdict(list)
    single = {}
    for row in tsv.splitlines()[1:]:
        values = row.split("\t", 11)
        if mark_words and values[0] == "5":
            key = tuple(values[1:5])
            single[key] = key not in single and len(values) == 12 and len(values[-1].split()) == 1
        if len(values) != 12 or values[0] != "5" or not values[-1].strip():
            continue
        x, y, w, h = map(int, values[6:10])
        confidence = float(values[10])
        if confidence >= 0 and w > 0 and h > 0 and 0 <= x < x+w <= width and 0 <= y < y+h <= height:
            groups[tuple(values[1:5])].append((x, y, x+w, y+h, confidence, values[-1].strip()))
    result = []
    for key, words in groups.items():
        x, y = min(w[0] for w in words), min(w[1] for w in words)
        right, bottom = max(w[2] for w in words), max(w[3] for w in words)
        parts = [w[5] for w in words]
        if preserve_number_boundaries:
            for i in range(1, len(parts)):
                if parts[i-1][-1].isdecimal() and parts[i][0].isdecimal():
                    parts[i] = " " + parts[i]
        result.append(dict(x=round(540*x/width), y=round(1200*y/height),
                           w=round(540*(right-x)/width), h=round(1200*(bottom-y)/height),
                           confidence=sum(w[4] for w in words) / (100 * len(words)),
                           text="".join(parts)))
        if mark_words:
            result[-1]["single_word"] = single[key]
    return result


def read(data, *, digits=False, preserve_number_boundaries=False, mark_words=False):
    import numpy as np

    gray = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_GRAYSCALE)
    if gray is None:
        raise ValueError("Empty image")
    if not digits and gray.shape[1] < 800:
        gray = cv.resize(gray, None, fx=2, fy=2, interpolation=cv.INTER_CUBIC)
        data = cv.imencode(".png", gray)[1].tobytes()
    return _recognize(data, gray.shape, "6" if digits else "11", digits,
                      preserve_number_boundaries=preserve_number_boundaries, mark_words=mark_words)


def single_line(gray, *, strict=False):
    from .registration import clean
    data = cv.imencode(".png", gray)[1].tobytes()
    try:
        rows = _recognize(data, gray.shape, "7", False)
    except (OSError, ValueError, subprocess.SubprocessError):
        if strict:
            raise
        return None
    if len(rows) == 1:
        return clean(rows[0]["text"]), rows[0]["confidence"]


def _recognize(data, shape, mode, digits, *, preserve_number_boundaries=False, mark_words=False):
    cmd = ["/usr/bin/tesseract", "stdin", "stdout", "-l", "eng" if digits else "jpn+eng",
           "--psm", mode]
    if digits:
        cmd.extend(["-c", "tessedit_char_whitelist=0123456789/"])
    out = subprocess.run([*cmd, "tsv"], input=data, capture_output=True, timeout=1.8 if digits or mode == "7" else 8,
                         check=True, env={"PATH": "/usr/bin:/bin", "OMP_THREAD_LIMIT": "1", "LANG": "C.UTF-8"})
    return lines(out.stdout.decode("utf-8"), shape[1], shape[0],
                 preserve_number_boundaries=preserve_number_boundaries, mark_words=mark_words)
