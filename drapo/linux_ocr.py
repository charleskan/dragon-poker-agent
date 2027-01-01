import re
import subprocess
from collections import defaultdict
from unicodedata import category, normalize

import cv2 as cv

PANEL_MARKS = "-_=|()[]{}.,:;'\"`"
PANEL_LAYOUT = PANEL_MARKS + "─━―·•。【】「」『』〈〉《》"
BUTTON_RIM = PANEL_LAYOUT + "〔〕〖〗│┃═║‐–—、・"


def literal_button(text):
    if not isinstance(text, str) or text.count("OK") != 1:
        return False
    return all(c in BUTTON_RIM or c in "‑‒﹘﹣－․‥…" or category(c) in ("Ps", "Pe", "Pi", "Pf")
               for mark in text.replace("OK", "") for c in mark + normalize("NFKC", mark))


def _box(x, y, right, bottom, width, height):
    return round(540*x/width), round(1200*y/height), round(540*(right-x)/width), round(1200*(bottom-y)/height)


def _calendar_bounds(row, raw, words, width, height):
    left = right = -1
    ordered = True
    at = None
    for index, (fields, word) in enumerate(zip(raw, words), 1):
        if (not all(v.isascii() and v.isdecimal() for v in fields[1:10]) or fields[5] != str(index)
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", fields[10]) or not 0 <= word[4] <= 100
                or not fields[-1].isprintable() or fields[-1].split() != [word[5]] or fields[-1] != word[5]):
            return
        if word[0] <= left or word[2] <= right:
            ordered = False
        left, right = word[0], word[2]
        if "@" in normalize("NFKC", word[5]):
            at = (*word[:4], width, height)
    bounds = (min(w[0] for w in words), min(w[1] for w in words),
              max(w[2] for w in words), max(w[3] for w in words), width, height)
    if not ordered:
        row["_extent_raw"] = bounds
        return
    row["_row_raw"] = bounds
    if at and normalize("NFKC", row["text"]).count("@") == 1:
        row["_at_raw"] = at


def _mark_words(row, source, key, words, width, height, calendar_bounds):
    raw = source[key]
    end_x, end_y = row["x"] + row["w"], row["y"] + row["h"]
    digits = [w for w in words if any(c.isdecimal() for c in normalize("NFKC", w[5]))]
    digit_top = min((1200 * word[1] // height for word in digits), default=0)
    digit_end = min(((1200 * word[3]+height-1)//height for word in digits), default=end_y)
    if digit_end < end_y:
        row["_digit_end"] = digit_end
    row["single_word"] = len(raw) == 1 and len(raw[0][-1].split()) == 1
    row["words_complete"] = False
    if len(raw) != len(words) or any(key[:i] in source for i in range(len(key))):
        return
    if calendar_bounds:
        _calendar_bounds(row, raw, words, width, height)
    if end_x > 540 or end_y > 1200:
        return
    overflow = False
    right = scaled_right = 0
    for index, (fields, word) in enumerate(zip(raw, words), 1):
        if (not all(v.isascii() and v.isdecimal() for v in fields[1:10]) or fields[5] != str(index)
                or not 0 <= word[4] <= 100 or not fields[-1].isprintable() or len(fields[-1].split()) != 1):
            return
        x, y, w, h = _box(*word[:4], width, height)
        if not (right <= word[0] and scaled_right <= x and w > 0 and h > 0
                and row["x"] <= x and row["y"] <= y):
            return
        overflow = overflow or x+w > end_x or y+h > end_y
        right, scaled_right = word[2], x+w
        if index == 1:
            first_box = (x, y, w, h)
    marks = normalize("NFKC", row["text"]).count("@")
    if overflow and (marks or not all(
            row["x"]*width <= 540*left < 540*r <= end_x*width
            and row["y"]*height <= 1200*top < 1200*bottom <= end_y*height
            for left, top, r, bottom, *_ in words)):
        return
    row["words_complete"] = True
    others = []
    for left, top, right, bottom, _, text in words:
        if any(c.isalpha() and c not in "OK" for c in normalize("NFKC", text)):
            x, y = 540*left//width, 1200*top//height
            others.append((x, y, (540*right+width-1)//width-x, (1200*bottom+height-1)//height-y))
    if others:
        row["_other_letter_boxes"] = tuple(others)
    if digit_top > row["y"]:
        row["_digit_top"] = digit_top
    if len(raw) == 1:
        text = raw[0][-1]
        if literal_button(text):
            row["_literal_button"] = True
        if text != "OK" and text.count("OK") == 1:
            kinds = {category(c)[0] for c in text.replace("OK", "")}
            row["_button_affix"] = ("P" in kinds, "S" in kinds, bool(kinds - {"P", "S"}))
    if words[0][5] in ("@", "＠") and marks == 1:
        row["coin_mark_box"] = first_box


def lines(tsv, width, height, *, preserve_number_boundaries=False, mark_words=False, calendar_bounds=False):
    groups = defaultdict(list)
    raw = defaultdict(list)
    for row in tsv.splitlines()[1:]:
        values = row.split("\t", 11)
        if mark_words and values[0] == "5":
            raw[tuple(values[1:5])].append(values)
        if len(values) != 12 or values[0] != "5" or not values[-1].strip():
            continue
        x, y, w, h = map(int, values[6:10])
        confidence = float(values[10])
        if confidence >= 0 and w > 0 and h > 0 and 0 <= x < x+w <= width and 0 <= y < y+h <= height:
            groups[tuple(values[1:5])].append((x, y, x+w, y+h, confidence, values[-1].strip()))
    calendar_bounds = calendar_bounds and raw.keys() == groups.keys()
    result = []
    for key, words in groups.items():
        x, y = min(w[0] for w in words), min(w[1] for w in words)
        right, bottom = max(w[2] for w in words), max(w[3] for w in words)
        parts = [w[5] for w in words]
        if preserve_number_boundaries:
            for i in range(1, len(parts)):
                if parts[i-1][-1].isdecimal() and parts[i][0].isdecimal():
                    parts[i] = " " + parts[i]
        x, y, w, h = _box(x, y, right, bottom, width, height)
        result.append(dict(x=x, y=y, w=w, h=h,
                           confidence=sum(word[4] for word in words) / (100 * len(words)),
                           text="".join(parts)))
        if mark_words:
            _mark_words(result[-1], raw, key, words, width, height, calendar_bounds)
    return result


def read(data, *, digits=False, preserve_number_boundaries=False, mark_words=False, calendar_bounds=False):
    import numpy as np

    gray = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_GRAYSCALE)
    if gray is None:
        raise ValueError("Empty image")
    if not digits and gray.shape[1] < 800:
        gray = cv.resize(gray, None, fx=2, fy=2, interpolation=cv.INTER_CUBIC)
        data = cv.imencode(".png", gray)[1].tobytes()
    options = dict(preserve_number_boundaries=preserve_number_boundaries, mark_words=mark_words)
    if calendar_bounds and mark_words:
        options["calendar_bounds"] = True
    return _recognize(data, gray.shape, "6" if digits else "11", digits, **options)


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


def _recognize(data, shape, mode, digits, *, preserve_number_boundaries=False, mark_words=False, calendar_bounds=False):
    cmd = ["/usr/bin/tesseract", "stdin", "stdout", "-l", "eng" if digits else "jpn+eng",
           "--psm", mode]
    if digits:
        cmd.extend(["-c", "tessedit_char_whitelist=0123456789/"])
    out = subprocess.run([*cmd, "tsv"], input=data, capture_output=True, timeout=1.8 if digits or mode == "7" else 8,
                         check=True, env={"PATH": "/usr/bin:/bin", "OMP_THREAD_LIMIT": "1", "LANG": "C.UTF-8"})
    options = dict(preserve_number_boundaries=preserve_number_boundaries, mark_words=mark_words)
    if calendar_bounds and mark_words:
        options["calendar_bounds"] = True
    return lines(out.stdout.decode("utf-8"), shape[1], shape[0], **options)
