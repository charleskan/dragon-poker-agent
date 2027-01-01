import json
import re
from collections import Counter
from itertools import combinations
from subprocess import CalledProcessError, TimeoutExpired
from time import monotonic

import cv2 as cv
import numpy as np
from django.core.exceptions import ObjectDoesNotExist
from django.utils import timezone

from drapo.window import menu_pixels
from .game_memory import game_version, hints_enabled
from .models import Job, MCPTestGrant, ScreenIncident, VisualTransition
from .scan_stars import badge_rows
from .targets import binding, digest
from .tier_counts import count_bands
from .vmos_observer import same_menu


SELECTED_COUNTERS = ("readable", "no_selection", "no_glyph", "unreadable", "conflict", "other_conflict")
TIER_IDENTITIES = ("matched", "mismatch", "ambiguous", "unreadable")
TIER_IDENTITY_REASONS_BY_STATE = {
    "unreadable": ("role", "catalogue", "quest", "anchors", "point", "ocr", "box", "title_bounds",
                   "price_bounds", "both_bounds", "empty", "no_exact"),
    "ambiguous": ("duplicate", "duplicate_prices", "duplicate_catalogue", "titles_no_exact",
                  "titles_one_exact", "titles_many_exact"),
    "mismatch": ("price", "other_tier"),
}
TIER_IDENTITY_REASONS = tuple(reason for group in TIER_IDENTITY_REASONS_BY_STATE.values() for reason in group)
TIER_ISSUES = ("geometry", "price_ocr", "price_value", "count_ocr", "target_delta", "target_ink", "other_value",
               "price_bounds", "price_duplicate", "count_bounds", "count_duplicate", "count_digits",
               *(f"title_badge_{row}_{region}" for row in ("target", "neighbor") for region in ("top", "center", "edge")),
               *(f"{field}_{reason}" for field in ("header", "title_badge", "price_ink", "target_ink", "other_ink")
                 for reason in ("correlation", "strokes")))


def _ocr_line(line):
    return (isinstance(line, dict) and type(line.get("text")) is str
            and all(type(line.get(k)) is int for k in ("x", "y", "w", "h")))


def _read_counters(bands):
    from drapo.linux_ocr import read

    cells = []
    for y, digits in bands.items():
        if digits is None:
            continue
        h, w = digits.shape
        ink = digits.any(axis=0)
        parts = np.count_nonzero(ink & ~np.r_[False, ink[:-1]])
        if parts:
            glyph = cv.resize(digits, (round(w*48/h), 48), interpolation=cv.INTER_CUBIC)
            cells.append((y, glyph, parts))
    if not cells:
        return {}
    width = max(glyph.shape[1] for _, glyph, _ in cells) + 48
    sheet = np.full((96*len(cells), width), 255, np.uint8)
    for i, (_, glyph, _) in enumerate(cells):
        x = (width-glyph.shape[1])//2
        sheet[96*i+24:96*i+72, x:x+glyph.shape[1]] = 255-glyph
    try:
        rows = read(cv.imencode(".png", sheet)[1].tobytes(), digits=True, preserve_number_boundaries=True)
    except (OSError, ValueError, CalledProcessError, TimeoutExpired, cv.error):
        return {}
    if not isinstance(rows, list) or not all(_ocr_line(row) for row in rows):
        return {}
    result = {}
    for i, (y, glyph, parts) in enumerate(cells):
        start, end = i*1200/len(cells), (i+1)*1200/len(cells)
        hits = [r for r in rows if r["y"] < end and r["y"]+r["h"] > start]
        if len(hits) != 1:
            continue
        row = hits[0]
        text = row["text"]
        w = glyph.shape[1]
        x = (width-w)//2
        top = (row["y"]-start)*len(sheet)/1200
        bottom = top + row["h"]*len(sheet)/1200
        if (re.fullmatch(r"0|[1-9][0-9]{0,5}", text) and parts == len(text) and w < 48*len(text)
                and 0 < top < 36 and 60 < bottom < 96 and row["w"] > 0
                and abs(row["x"]*width/540-x) <= 6 and abs((row["x"]+row["w"])*width/540-x-w) <= 6):
            result[y] = int(text)
    return result


def inspect_tier_counts(image, point):
    return _inspect_tier_counts(image, point, None)


_PRICE_LINE = re.compile(r"STP(?:最大)?\s*(0|[1-9][0-9]{0,3})\s*消費(?:全[0-9]+戦|\(全[0-9]+戦\))?")
_NUMERIC = str.maketrans("０１２３４５６７８９ＳＴＰ（）", "0123456789STP()")


def _confirm_tier_price(image, anchors, i, expected):
    from drapo.linux_ocr import read

    y = anchors[i]
    end = min(y+72, anchors[i+1]-35 if i+1 < len(anchors) else 1098)
    crop = image[y:end, 252:]
    lines = read(cv.imencode(".png", crop)[1].tobytes(), preserve_number_boundaries=True)
    if not isinstance(lines, list) or not all(_ocr_line(line) for line in lines):
        return False
    costs = []
    for line in lines:
        text = line["text"].strip().translate(_NUMERIC)
        if re.fullmatch(r"クリアー?回数\s*(0|[1-9][0-9]{0,5})\s*回", text):
            continue
        match = _PRICE_LINE.fullmatch(text)
        x, top, w, h = (line[k] for k in ("x", "y", "w", "h"))
        if not match or not (0 < x < x+w < 540 and 0 < top < top+h < 1200):
            return False
        costs.append((y + top*(end-y)/1200, y + (top+h)*(end-y)/1200, int(match[1])))
    issues = set()
    assigned = _assign_tier_values(anchors, costs, 5, 36, "price", issues)
    return not issues and assigned[y] == [expected]


def inspect_tier_identity(tenant, quest, image, point, *, diagnostics=None):
    from drapo.linux_ocr import read
    from drapo.registration import clean
    from .cloud_vision import event_quests
    from .vmos_route import V08Identity

    def reject(reason, status="unreadable"):
        if isinstance(diagnostics, dict):
            diagnostics["tier_identity_reason"] = reason
        return status

    if isinstance(diagnostics, dict):
        diagnostics.pop("tier_identity_reason", None)
    stage = "catalogue"
    try:
        data = tenant.activities
        if (tenant.provider != "vmos" or not isinstance(data, dict) or data.get("complete") is not True
                or not data.get("build") or data["build"] != game_version(tenant)
                or not isinstance(data.get("keys"), list) or not isinstance(data.get("events"), dict)):
            return reject("catalogue")
        if not isinstance(image, np.ndarray) or image.shape != (1200, 540, 3) or image.dtype != np.uint8:
            return reject("anchors")
        if (type(point) is not tuple or len(point) != 2 or not all(type(v) is int for v in point)
                or not 273 <= point[0] < 531):
            return reject("point")
        stage = "role"
        if not tenant.signature or V08Identity(tenant.signature).owns(image) is not True:
            return reject("role")
        stage = "catalogue"
        tiers = list(event_quests(data, vmos=True))
        if len(tiers) != len(data["keys"]) or len(tiers) != len(data["events"]):
            return reject("catalogue")
        stage = "quest"
        if quest not in tiers or quest.until and quest.until <= timezone.now():
            return reject("quest")
        stage = "anchors"
        anchors = [y for y, _ in (badge_rows(image) or count_bands(image))]
        if not 1 <= len(anchors) <= 10 or any(b-a <= 72 or round((b-a)/115) != 1 for a, b in zip(anchors, anchors[1:])):
            return reject("anchors")
        selected = [y for y in anchors if 185 <= y-35 <= point[1] <= y+11 < 1098 and y+36 <= 1098]
        if len(selected) != 1:
            return reject("point")
        y, = selected
        i = anchors.index(y)
        start = max(185, y-42, anchors[i-1]+72 if i else 185)
        end = min(y+36, anchors[i+1]-35 if i+1 < len(anchors) else 1098)
        if not start <= point[1] < end:
            return reject("point")
        stage = "ocr"
        pad = 4
        region = image[start:end, 252:]
        padded = cv.copyMakeBorder(region, pad, pad, pad, pad, cv.BORDER_CONSTANT, value=(255, 255, 255))
        height, width = padded.shape[:2]
        crop = cv.resize(padded, None, fx=4, fy=4, interpolation=cv.INTER_CUBIC)
        lines = read(cv.imencode(".png", crop)[1].tobytes(), preserve_number_boundaries=True)
        if not isinstance(lines, list) or not all(_ocr_line(line) for line in lines):
            return reject("ocr")
        names = Counter(clean(q.difficulty) for q in tiers)
        fragments, prices = [], []
        title_outside = price_outside = price_edge = split_price = False
        for line in lines:
            x, top, w, h = (line[k] for k in ("x", "y", "w", "h"))
            if not (0 <= x < x+w <= 540 and 0 <= top < top+h <= 1200):
                return reject("box")
            text = clean(line["text"])
            if "STP" in text and re.search(r"\d\s+\d", line["text"]):
                split_price = True
                continue
            prices.extend(int(n) for n in re.findall(r"STP(?:最大)?([0-9]+)", text))
            left = round(x * width / 540) - pad
            right = round((x+w) * width / 540) - pad
            bottom = start + round((top+h) * height / 1200) - pad
            top = start + round(top * height / 1200) - pad
            inside = 0 < left < right < region.shape[1] and start < top < bottom < end
            center = (top+bottom)/2 - y
            if re.fullmatch(r"STP(?:最大)?[0-9]+消費(?:全[0-9]+戦|\(全[0-9]+戦\))?", text):
                if not 5 < center < 36 or not 0 < bottom-top <= 31:
                    price_outside = True
                elif not inside:
                    price_edge = left < right and bool(_PRICE_LINE.fullmatch(line["text"].strip().translate(_NUMERIC)))
                    price_outside = True
            elif inside and -35 < center < 11 and bottom-top <= 46:
                fragments.append((x, x+w, line["y"], line["y"]+h, text))
            elif text in names:
                title_outside = True
        if quest.stp is not None and any(n != quest.stp for n in prices):
            return reject("price", "mismatch")
        if split_price:
            return reject("both_bounds" if title_outside else "price_bounds")
        fragments.sort()
        labels = [part[4] for part in fragments]
        if len(labels) > 1:
            hits = sum(names[label] for label in labels)
            joined = "".join(labels)
            tops, bottoms = zip(*[part[2:4] for part in fragments])
            if (not hits and names[joined] and len(lines) == len(labels) + len(prices)
                    and all(labels) and max(tops) < min(bottoms)
                    and all(0 <= (b[0]-a[1])*width/540 <= 10 for a, b in zip(fragments, fragments[1:]))
                    and all((max(row)-min(row))*height/1200 <= 5 for row in (tops, bottoms))):
                labels = [joined]
        if price_outside and not (price_edge and not title_outside and prices == [quest.stp]
                                  and labels == [clean(quest.difficulty)] and names[labels[0]] == 1
                                  and _confirm_tier_price(image, anchors, i, quest.stp)):
            return reject("both_bounds" if title_outside else "price_bounds")
        if title_outside:
            return reject("title_bounds")
        if len(prices) > 1:
            return reject("duplicate_prices", "ambiguous")
        if len(labels) > 1:
            return reject(("titles_no_exact", "titles_one_exact", "titles_many_exact")[min(hits, 2)], "ambiguous")
        if not labels:
            return reject("empty")
        matches = [q for q in tiers if clean(q.difficulty) == labels[0]]
        if not matches:
            return reject("no_exact")
        if len(matches) != 1:
            return reject("duplicate_catalogue", "ambiguous")
        return "matched" if matches[0] == quest else reject("other_tier", "mismatch")
    except (OSError, ValueError, TypeError, AttributeError, CalledProcessError, TimeoutExpired, cv.error):
        return reject(stage)


def _assign_tier_values(anchors, items, low, high, kind, issues):
    values = {y: [] for y in anchors}
    for top, bottom, number in items:
        center = (top + bottom) / 2
        matches = [y for y in anchors if y+low < center < y+high]
        if (not 0 < bottom-top <= high-low or len(matches) != 1
                or any(y != matches[0] and top < y+72 and bottom > y-35 for y in anchors)):
            issues.add(kind + "_bounds")
            continue
        hits = values[matches[0]]
        if hits:
            issues.add(kind + "_duplicate")
        hits.append(number)
    return values


def _inspect_tier_counts(image, point, glyphs, *, layout=None):
    from drapo.linux_ocr import read
    from drapo.registration import valid_level

    if not isinstance(image, np.ndarray) or image.shape != (1200, 540, 3) or image.dtype != np.uint8:
        return []
    badges = badge_rows(image)
    anchors = [y for y, _ in badges]
    strips = count_bands(image)
    crop = image[185:1098, 252:540]
    if anchors:
        strip = np.zeros_like(crop)
        for y in anchors:
            start, end = max(y + 5, 185), min(y + 72, 1098)
            if start < end:
                strip[start-185:end-185] = crop[start-185:end-185]
        crop = strip
    try:
        lines = read(cv.imencode(".png", crop)[1].tobytes(), preserve_number_boundaries=True)
    except (OSError, ValueError, CalledProcessError, TimeoutExpired, cv.error):
        if not strips:
            return []
        lines = []
    if not isinstance(lines, list):
        return []
    labels, costs, counts = [], [], []
    issues = set()
    for line in lines:
        if not _ocr_line(line):
            return []
        x, y, w, h = (line[k] for k in ("x", "y", "w", "h"))
        inside = 0 < x < x+w < 540 and 0 < y < y+h < 1200
        text = line["text"].strip().translate(_NUMERIC)
        if match := _PRICE_LINE.fullmatch(text):
            kind, items = "price", costs
        elif match := re.fullmatch(r"クリアー?回数\s*(0|[1-9][0-9]{0,5})\s*回", text):
            kind, items = "count", counts
        else:
            if inside and not anchors and (valid_level(text) or re.fullmatch(r"[^【】]+【[^【】]+】", text)):
                labels.append(round(185 + y * len(crop) / 1200) + 30)
            continue
        if not inside:
            issues.add(kind + "_bounds")
            continue
        top = 185 + y * len(crop) / 1200
        bottom = 185 + (y+h) * len(crop) / 1200
        items.append((top, bottom, int(match[1])))
    anchors = anchors or sorted(labels)
    bands = {}
    for y, digits in strips:
        aligned = [a for a in anchors if a+36 < y+56 < a+72]
        if not aligned:
            anchors.append(y)
        key = aligned[0] if aligned else y
        if len(aligned) > 1 or key in bands:
            return []
        bands[key] = digits
    anchors.sort()
    if not 1 <= len(anchors) <= 10 or any(b-a <= 72 or round((b-a)/115) != 1 for a, b in zip(anchors, anchors[1:])):
        return []
    if any(top < anchors[0]-35 for top, _, _ in costs + counts):
        return []

    prices = _assign_tier_values(anchors, costs, 5, 36, "price", issues)
    numbers = _assign_tier_values(anchors, counts, 36, 72, "count", issues)
    counters = _read_counters(bands)
    selected = []
    if (type(point) is tuple and len(point) == 2 and all(type(v) is int for v in point)
            and 273 <= point[0] < 531):
        selected = [y for y in anchors if 185 <= y-35 <= point[1] <= y+11 < 1098]
    if glyphs is not None:
        glyphs.extend(bands.get(y) for y in anchors)
    rows = []
    for i, y in enumerate(anchors, 1):
        price = prices[y][0] if len(prices[y]) == 1 else None
        hits = numbers[y]
        clears = hits[0] if len(hits) == 1 else None
        if y in bands:
            number = counters.get(y)
            if number is not None and any(n != number for n in hits):
                issues.add("count_digits")
            clears = number if not hits or hits == [number] else None
        row = dict(row=i, stp=price, clears=clears, selected=y == selected[0] if len(selected) == 1 else None)
        if layout is not None and clears is None and len(hits) == 1:
            row["hint"] = hits[0]
        rows.append(row)
    if layout is not None:
        ranks = dict(badges)
        layout.update(anchors=anchors, badges=[ranks.get(y) for y in anchors], ocr_issues=issues,
                      price_conflict=any(k.startswith("price_") for k in issues),
                      count_conflict=any(k.startswith("count_") for k in issues))
    return rows


def read_selected_counter(image, point):
    glyphs = []
    rows = _inspect_tier_counts(image, point, glyphs)
    return _selected_counter(rows, glyphs)


def _same_digits(a, b):
    return a.shape == b.shape and (np.array_equal(a > 0, b > 0) or np.ptp(a) and np.ptp(b)
                                    and cv.matchTemplate(a, b, cv.TM_CCOEFF_NORMED)[0, 0] >= .94)


def _selected_counter(rows, glyphs):
    selected = [i for i, row in enumerate(rows) if row["selected"] is True]
    if len(selected) != 1:
        return "no_selection"
    target = selected[0]
    if glyphs[target] is None:
        return "no_glyph"
    if rows[target]["clears"] is None:
        return "unreadable"
    result = "readable"
    items = [(i, row["clears"], glyphs[i]) for i, row in enumerate(rows)
             if glyphs[i] is not None and row["clears"] is not None]
    for (i, n, a), (j, m, b) in combinations(items, 2):
        if n != m and _same_digits(a, b):
            if target in (i, j):
                return "conflict"
            result = "other_conflict"
    return result


def _readback_page(image, point):
    page, glyphs = {}, []
    rows = _inspect_tier_counts(image, point, glyphs, layout=page)
    state = _selected_counter(rows, glyphs)
    if state == "no_selection":
        return
    anchors = page["anchors"]
    if anchors[0] < 220 or anchors[-1]+72 > 1098:
        return
    gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    header = gray[185:min(245, anchors[0]-35), 252:531]
    if not header.size or not np.ptp(header):
        return
    target = next(i for i, r in enumerate(rows) if r["selected"])
    for y in anchors:
        if not np.ptp(gray[y-35:y-12, 273:531]) or not np.ptp(gray[y+12:y+36, 273:419]):
            return
    page.update(rows=rows, glyphs=glyphs, target=target, gray=gray, state=state)
    return page


def tier_readable(before, point):
    page = _readback_page(before, point)
    return bool(page and page["state"] == "readable" and not page["price_conflict"] and not page["count_conflict"])


def _field_failure(a, b, failures=None):
    from .targets import _detail, _same_strokes

    if not (a.shape == b.shape and np.ptp(a) and np.ptp(b)
            and cv.matchTemplate(a, b, cv.TM_CCOEFF_NORMED)[0, 0] >= .94):
        return "correlation"
    if not _same_strokes(b, _detail(a), "$difficulty", failures):
        return "strokes"


def _same_field(a, b):
    return _field_failure(a, b) is None


def _bound_rows(a, b, aligned):
    for i, (y, z) in enumerate(zip(a["anchors"], b["anchors"])):
        if abs(y-z) <= 3:
            yield i, y, z if aligned else y, a["rows"][i], b["rows"][i]


def _stroke_regions(mask):
    badge, price, split = 35 - 12, 35 + 5, 419 - 273
    if mask[:badge].any():
        yield "top"
    if mask[badge:price].any() or mask[price:, split:].any():
        yield "center"
    if mask[price:, :split].any():
        yield "edge"


def _table_issues(a, b, aligned):
    mismatch = (a["target"] != b["target"] or a["badges"] != b["badges"]
                or any(abs(x-y) > 3 for x, y in zip(a["anchors"], b["anchors"])))
    if mismatch:
        yield "geometry"
    first, second = a["gray"], b["gray"]
    bottom = min(245, a["anchors"][0]-35, b["anchors"][0]-35)
    if reason := _field_failure(first[185:bottom, 252:531], second[185:bottom, 252:531]):
        yield "header_" + reason
    for i, y, z, old, new in _bound_rows(a, b, aligned):
        if old["stp"] is not None and new["stp"] is not None and old["stp"] != new["stp"]:
            yield "price_value"
        failures = []
        if reason := _field_failure(first[y-35:y+12, 273:531], second[z-35:z+12, 273:531], failures):
            yield "title_badge_" + reason
            if failures and not mismatch:
                row = "target" if i == a["target"] else "neighbor"
                for region in _stroke_regions(failures[0]):
                    yield f"title_badge_{row}_{region}"
        if reason := _field_failure(first[y+12:y+36, 273:419], second[z+12:z+36, 273:419]):
            yield "price_ink_" + reason


def _page_issues(pages, aligned):
    if not all(pages):
        yield False, "unreadable", "geometry"
        return
    if any(p["price_conflict"] for p in pages):
        yield False, "conflict", "price_ocr"
    for a, b in combinations(pages, 2):
        for issue in _table_issues(a, b, aligned):
            yield False, "conflict", issue
    if any(p["count_conflict"] or p["state"] in ("conflict", "other_conflict") for p in pages):
        yield True, "conflict", "count_ocr"
    if any(p["state"] != "readable" for p in pages):
        yield True, "unreadable", "count_ocr"
    for page in pages:
        for issue in page["ocr_issues"]:
            yield issue.startswith("count_"), "conflict", issue
    target = pages[0]["target"]
    if any(p["target"] != target or abs(p["anchors"][target]-pages[0]["anchors"][target]) > 3 for p in pages):
        return
    start, *observed = (p["rows"][target]["clears"] for p in pages)
    if start is not None and None not in observed and (len(set(observed)) != 1 or observed[0]-start not in (0, 1)):
        yield True, "conflict", "target_delta"
    for old, new in combinations(pages, 2):
        for i, y, z, a, b in _bound_rows(old, new, aligned):
            left, right = old["gray"][y+40:y+71, 365:419], new["gray"][z+40:z+71, 365:419]
            if i == target and (a["clears"] is None or b["clears"] is None):
                continue
            if i == target and a["clears"] != b["clears"]:
                glyph, other = old["glyphs"][i], new["glyphs"][i]
                if (glyph is not None and other is not None and _same_digits(glyph, other)) or _same_field(left, right):
                    yield True, "conflict", "target_ink"
            else:
                before, after = a.get("hint", a["clears"]), b.get("hint", b["clears"])
                if before is not None and after is not None and before != after:
                    yield True, "conflict", "other_value"
                if reason := _field_failure(left, right):
                    key = "target_ink_" if i == target else "other_ink_"
                    yield True, "unreadable" if before is None or after is None else "conflict", key + reason


def _compare_pages(*pages, aligned=True, issues=None):
    failures = _page_issues(pages, aligned)
    first = next(failures, None)
    if first:
        if issues is not None:
            issues.add(first[2])
            issues.update(issue for _, _, issue in failures)
        return first[:2]
    target = pages[0]["target"]
    start, end = (p["rows"][target]["clears"] for p in pages[:2])
    return True, "advanced" if end == start+1 else "unchanged"


def tier_retrospective(before, point, after, after_point, *, diagnostics=None):
    pages = _readback_page(before, point), _readback_page(after, after_point)
    if not isinstance(diagnostics, dict):
        return _compare_pages(*pages)[1]
    issues = set()
    status = _compare_pages(*pages, issues=issues)[1]
    unaligned, prior = status, issues
    if all(pages) and pages[0]["anchors"] != pages[1]["anchors"]:
        prior = set()
        unaligned = _compare_pages(*pages, aligned=False, issues=prior)[1]
    diagnostics.update(issues=sorted(issues), unaligned=unaligned, unaligned_issues=sorted(prior))
    return status


def tier_review(before, point, first, second, *, revisit=False):
    if first is second:
        return False, "unreadable"
    pages = tuple(_readback_page(image, point) for image in (before, first, second))
    issues = set() if revisit is True else None
    result = _compare_pages(*pages, issues=issues)
    if (issues == {"title_badge_strokes", "title_badge_neighbor_center"}
            and _compare_pages(*pages[1:]) == (True, "unchanged")):
        return True, "conflict"
    return result


def tier_readback(before, point, first, second):
    return tier_review(before, point, first, second)[1]


def _tier_regions(before, after, old_y, new_y, x, dy):
    result = {}
    for name, left, right, top, bottom in (("main", 273, 419, -35, -13), ("subtitle", 419, 531, -35, -13),
                                            ("badge", 273, 531, -12, 12), ("touch", x-8, x+8, dy-8, dy+8)):
        a = before[old_y+top:old_y+bottom, left:right]
        b = after[new_y+top:new_y+bottom, left:right]
        result[name] = bool(a.shape == (bottom-top, right-left) and _same_field(a, b))
    return result


def _tier_page(raw, identity, tiers, ranks, deadline):
    from drapo.linux_ocr import read

    frame = raw if isinstance(raw, np.ndarray) else cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_COLOR)
    if frame is None or frame.shape != (1200, 540, 3) or not identity.owns(frame):
        return "role"
    rows = badge_rows(frame)
    if not rows or [rank for _, rank in rows] != ranks or any(b[0] - a[0] < 47 for a, b in zip(rows, rows[1:])):
        return "badge_page"
    amounts = []
    for right in (419, 540):
        if monotonic() + 8 >= deadline:
            return "ocr_timeout"
        crop = frame[185:1098, 252:right]
        for r in read(cv.imencode(".png", crop)[1].tobytes()):
            match = re.fullmatch(r"STP(?:最大)?([0-9]+)消費(?:全[0-9]+戦)?", re.sub(r"[\W_]", "", r["text"]))
            if match:
                amounts.append((int(match[1]), 185 + r["y"] * len(crop) / 1200))
    costs = {q.key: {n for n, top in amounts if 5 < top - y < 36} == {q.stp}
             for q, (y, _) in zip(tiers, rows)}
    return frame, {q.key: y for q, (y, _) in zip(tiers, rows)}, costs


def _snapshot(frame, rows, focus):
    return dict(rows=rows, focus=focus, body=frame[142:1098].copy(), preview=menu_pixels(frame))


def _stable_table(prior, current):
    ys = [y for y, _ in prior["rows"]]
    if len(set(prior["focus"])) != 2 or not set(prior["focus"]).issubset(ys):
        return False
    top, end = ys[0] - 42 - 142, ys[-1] + 61 - 142
    return bool(0 <= top < end <= len(current) and
                same_menu(prior["body"][top:end, 252:], current[top:end, 252:]))


def _stability(prior, image, identity, *, diagnostic=False):
    body = prior["body"]
    current = image[142:1098]
    checks = dict(role=bool(identity.owns(image)), badges=badge_rows(image) == prior["rows"],
                  focus=all(same_menu(body[y-177:y-106, 252:], image[y-35:y+36, 252:]) for y in prior["focus"]),
                  body=bool(same_menu(body, current)))
    if diagnostic or (checks["role"] and checks["badges"] and checks["focus"] and not checks["body"]):
        checks.update(stable_table=_stable_table(prior, current),
                      stable_list=bool(same_menu(body[:, 252:], current[:, 252:])),
                      stable_preview=bool(same_menu(prior["preview"], menu_pixels(image))))
    return checks


def _catalogue(tenant, quest):
    from drapo.registration import clean
    from .cloud_vision import event_quests
    from .scan_cache import tier_name

    data = tenant.activities
    if not data.get("build") or data["build"] != game_version(tenant):
        return [], {}, []
    tiers = sorted((q for q in event_quests(data, vmos=True) if q.jp == quest.jp and q.until == quest.until),
                   key=lambda q: q.row)
    if "★" in quest.difficulty:
        names = {q.key: tier_name(q.difficulty).rpartition(" ") for q in tiers}
    else:
        labels = {q.key: clean(q.difficulty) for q in tiers}
        if (len(tiers) < 2 or len({name.partition("【")[0] for name in labels.values()}) != 1
                or not all(re.fullmatch(r"[^【】]+【[^【】]+】", name) for name in labels.values())
                or not all(q.stp for q in tiers) or len({q.stp for q in tiers}) != len(tiers)):
            return [], {}, []
        names = {key: name.partition("【") for key, name in labels.items()}
    ranks = [names[q.key][2] for q in tiers]
    if not ranks or len(set(ranks)) != len(tiers) or len({q.row for q in tiers}) != len(tiers):
        return [], {}, []
    return tiers, names, ranks


def _named_geometry(quest, tiers, names, identity, raw, reference, sample, tap, stats, *, rule=None):
    from drapo.linux_ocr import read
    from drapo.registration import clean
    from drapo.vision_agent import RecoveryDecision
    from .targets import contains
    from .visual_memory import menu_vector, similar

    stats["geometry_only"] = True
    names = {key: "".join(parts) for key, parts in names.items()}
    source = reference.job.detail.get("id") if reference else None
    if reference and (source not in names or source == quest.key or tap["source"] != "model"):
        return "stage"

    def decode(data):
        if rule is not None:
            return data
        frame = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
        if frame is not None and frame.shape == (1200, 540, 3) and identity.owns(frame):
            return frame

    def page(frame, prefix):
        crop = frame[185:1098, 252:]
        labels, costs, locks = [], [], []
        if rule is not None and monotonic() + 8 >= rule["deadline"]:
            raise ValueError
        for row in read(cv.imencode(".png", crop)[1].tobytes()):
            text = clean(row["text"])
            y = 185 + row["y"] * len(crop) / 1200
            bottom = y + row["h"] * len(crop) / 1200
            if rule is not None and text not in names.values() and re.search(r"未[解開]放|ロック|LOCK|挑戦不可", text, re.I):
                locks.append((y, bottom))
            if text in names.values() or rule is not None and ("【" in text or "】" in text):
                x = 252 + row["x"] * crop.shape[1] / 540
                labels.append((text, (x, y, x + row["w"] * crop.shape[1] / 540, bottom)))
            elif match := re.fullmatch(r"STP(?:最大)?([0-9]+)消費(?:全[0-9]+戦)?", text):
                costs.append((int(match[1]), y, bottom))
        found, spans = {}, {}
        for q in tiers:
            boxes = [box for text, box in labels if text == names[q.key]]
            if len(boxes) != 1:
                continue
            top = boxes[0][1]
            prices = [c for c in costs if 35 < c[1] - top < 66]
            if len(prices) != 1 or prices[0][0] != q.stp or sum(n == q.stp for n, *_ in costs) != 1:
                continue
            _, price_y, bottom = prices[0]
            if rule is not None and (sum(35 < price_y - box[1] < 66 for _, box in labels) != 1
                                     or any(y < bottom and end > top for y, end in locks)):
                continue
            found[q.key] = boxes[0]
            spans[q.key] = (int(top), int(np.ceil(bottom)))
        for name, items in (("labels", labels), ("costs", costs), ("paired", found)):
            stats[prefix + name] = len(items)
        return found, labels, spans

    frame = decode(raw)
    if frame is None:
        return "role"
    current, labels, spans = page(frame, "")
    teacher = None
    if reference:
        try:
            teacher = decode(sample)
        except (TypeError, ValueError, cv.error):
            return "unavailable" if source in current and quest.key in current else "row_mismatch"
        if teacher is not None and rule is None:
            try:
                stats.update(page_same=bool(same_menu(menu_pixels(teacher), menu_pixels(frame))),
                             page_similar=similar(menu_vector(teacher), menu_vector(frame), whole=True))
            except (ValueError, cv.error):
                pass
    if quest.key not in current:
        return "row_mismatch"
    if not reference:
        return "reference_required"
    if source not in current:
        return "row_mismatch"
    if teacher is None:
        return "reference_role"
    earlier, old_labels, _ = page(teacher, "reference_")
    if not {source, quest.key} <= earlier.keys():
        return "row_mismatch"
    x, y = tap["x"], tap["y"]
    stats["source_inside"] = [k for k, box in earlier.items() if contains(box, (x, y))] == [source]
    if not stats["source_inside"]:
        return "source_point"

    def hits(position):
        return [k for k, box in current.items() if contains(box, position)]

    point = x, y - earlier[source][1] + current[quest.key][1]
    points = round(point[0] / .54), round(point[1] / 1.2)
    action = RecoveryDecision("tap", None, None, None, points=points).gesture()
    stats["old_point_on_source"] = hits((x, y)) == [source]
    stats["gesture_on_target"] = hits((action["x"], action["y"])) == [quest.key]
    stats["target_inside"] = hits(point) == [quest.key]
    if not stats["target_inside"]:
        return "target_point"
    if rule is not None:
        if not stats["old_point_on_source"] or not stats["gesture_on_target"]:
            return "target_point"
        for boxes, pos in ((old_labels, (x, y)), (labels, (x, y)), (labels, point), (labels, (action["x"], action["y"]))):
            if sum(contains(box, pos) for _, box in boxes) != 1:
                return "row_mismatch"
        start = min(spans[source][0], spans[quest.key][0])
        end = max(spans[source][1], spans[quest.key][1])
        rule.update(points=points, preview=menu_pixels(frame), named=(start, end, frame[start:end, 252:].copy()))
    stats["candidates"] = 1


def compare_tiers(tenant, quest, raw, created, *, reference=None, sample=None, tap=None,
                  rule=None, deadline=float("inf"), followup=None):
    from .vmos_route import V08Identity

    began = monotonic()
    stats = dict(candidates=0, historical_version_verified=False, historical_expiry_verified=False)
    if reference is not None:
        stats["posthoc"] = reference.created > created
        stats["reference_complete_before"] = reference.job.updated < created

    def finish(reason=None):
        if reason:
            stats["unknown"] = reason
        stats["elapsed_ms"] = round(1000 * (monotonic() - began))
        return dict(retrospective_only=True, comparison=stats)

    tiers, names, ranks = _catalogue(tenant, quest)
    if quest.key not in names:
        return finish("catalogue")
    if not tenant.signature:
        return finish("role")
    try:
        identity = V08Identity(tenant.signature)
        if rule is None and "★" not in quest.difficulty:
            return finish(_named_geometry(quest, tiers, names, identity, raw, reference, sample, tap, stats))
        current = _tier_page(raw, identity, tiers, ranks, deadline)
        if isinstance(current, str):
            return finish(current)
        frame, now, costs = current
        stats.update(stars=len(now), costs=sum(costs.values()))
        if reference is None:
            return finish("reference_required")
        source = reference.job.detail.get("id")
        if (source not in names or source == quest.key or not names[source][0]
                or names[source][0] != names[quest.key][0]):
            return finish("stage")
        earlier = _tier_page(sample, identity, tiers, ranks, deadline)
        if isinstance(earlier, str):
            return finish("reference_" + earlier)
        teacher, old, prices = earlier
        x, dy = tap["x"], tap["y"] - old[source]
        stats["source_inside"] = 273 <= x < 531 and -35 <= dy <= 11
        if not stats["source_inside"]:
            return finish("source_point")
        translated = now[quest.key] + dy
        stats["target_inside"] = sum(y-35 <= translated <= y+11 for y in now.values()) == 1 and (
            now[quest.key]-35 <= translated <= now[quest.key]+11)
        before = cv.cvtColor(teacher, cv.COLOR_BGR2GRAY)
        after = cv.cvtColor(frame, cv.COLOR_BGR2GRAY)
        for name, key in (("source", source), ("target", quest.key)):
            stats[name] = dict(_tier_regions(before, after, old[key], now[key], x, dy),
                               reference_cost=prices[key], current_cost=costs[key])
        if not stats["target_inside"]:
            return finish("target_point")
        if not all(all(stats[name].values()) for name in ("source", "target")):
            return finish("row_mismatch")
        rows, focus = list(zip(now.values(), ranks)), (now[source], now[quest.key])
        if rule is not None:
            points = round(x / .54), round(translated / 1.2)
            if not -35 <= round(points[1] * 1.2) - now[quest.key] <= 11:
                return finish("target_point")
            rule.update(points=points, **_snapshot(frame, rows, focus))
        elif followup is not None:
            try:
                later = cv.imdecode(np.frombuffer(followup, np.uint8), cv.IMREAD_COLOR)
                if later is not None and later.shape == frame.shape:
                    stats["stability"] = _stability(_snapshot(frame, rows, focus), later, identity, diagnostic=True)
            except Exception:
                pass
        stats["candidates"] = 1
        return finish()
    except TimeoutExpired:
        return finish("ocr_timeout")
    except (OSError, ValueError, CalledProcessError, cv.error):
        return finish("unavailable")


def _authorized(log, memory):
    from .vmos_access import authorized

    job = Job.objects.select_related("actor", "tenant").get(
        pk=log.job_id, execution=log.execution, active=True, result="running", stop="", action="run",
        tenant=memory.tenant, tenant__enabled=True, options__testRun=True, detail__id=memory.quest.key,
        detail__count=1)
    tenant = job.tenant
    grant = MCPTestGrant.objects.get(user=job.actor, tenant=tenant, all_stages=True, sync_role=True, scan_events=True)
    if (not job.execution or not job.actor.is_superuser or not job.actor.has_usable_password()
            or grant.expires and grant.expires <= timezone.now() or str(job.pk) not in grant.job_ids
            or not authorized(job, tenant) or tenant.removing or game_version(tenant) != memory.version
            or tenant.revision != memory.tenant.revision or tenant.signature != memory.signature
            or tenant.activities != memory.tenant.activities
            or memory.quest.until and memory.quest.until <= timezone.now()):
        raise ValueError
    return job, grant


def _source(memory, grant, tiers, names, as_of, *, exclude_job=None):
    from .screen_api import _has_image
    from .selection import selections
    from .vmos_route import V08Route

    quest = memory.quest
    if quest not in tiers or not names[quest.key][0] or not quest.stp:
        return
    siblings = {memory._scopes(V08Route.shared_key, quest=q)[0]: q for q in tiers
                if q.key != quest.key and q.stp and names[q.key][0] == names[quest.key][0]}
    edges = VisualTransition.active(grant.tenant, version=memory.version).filter(
        scope__in=siblings, action="tap", knowledge__target="$difficulty", knowledge__example=digest(quest.jp),
        expires_at=quest.until, verified__lt=as_of, consecutive_failures=0).values_list(
            "scope", "cue", "action", "successor", "knowledge__bound")
    keys = {}
    for scope, cue, action, successor, bound in edges:
        q = siblings[scope]
        if bound != binding("$difficulty", q):
            continue
        payload = json.dumps([str(grant.tenant_id), memory.version, (scope, cue, action, successor)], separators=(",", ":"))
        keys[digest(payload)[:32]] = q.key
    if not keys:
        return
    history = Job.objects.filter(pk__in=grant.job_ids, tenant=grant.tenant, actor=grant.user, active=False, stop="",
                                 action="run", result="success", updated__lt=as_of,
                                 detail__id__in=set(keys.values()), detail__count=1, detail__done=1)
    if exclude_job is not None:
        history = history.exclude(pk=exclude_job)
    taught, matches = {}, {}
    for prior in history.order_by("updated"):
        if prior.detail.get("reuse_truncated") or prior.created > prior.updated:
            continue
        rows = [r for r in prior.detail.get("reuse_trace", [])
                if keys.get(r.get("key")) == prior.detail["id"]]
        if not rows:
            continue
        matches[prior.pk] = rows
        if len(rows) == 1:
            key = rows[0]["key"]
            if rows[0] == dict(round=1, action="tap", key=key, kind="model_verified"):
                taught.setdefault(key, prior.updated)
    if not taught:
        return
    fallback = None
    refs = ScreenIncident.objects.filter(job_id__in=matches, phase="selection")
    for ref in refs.filter(_has_image()).select_related("job").defer("screenshot").order_by("-job__updated", "-pk"):
        prior = ref.job
        if not any(isinstance(r, dict) and r.get("target") == "$difficulty" and r.get("source") in ("model", "replay")
                   for r in ref.decisions):
            continue
        taps = selections(ref.decisions)
        rows = matches[prior.pk]
        if (len(rows) != 1 or len(taps) != 1 or len(ref.decisions) != 1
                or taps[0]["count"] != 1 or taps[0]["frame"] < 1
                or not prior.created <= ref.created <= prior.updated):
            return
        tap, key = taps[0], rows[0]["key"]
        if ("source_key" in ref.decisions[0] and tap.get("source_key") != key
                or rows[0] != dict(round=1, action="tap", key=key, kind=tap["source"] + "_verified")):
            return
        if tap["source"] == "model":
            fallback = ref, tap, key
            break
        if "★" in quest.difficulty and not fallback and key in taught and taught[key] < prior.created:
            fallback = ref, tap, key
    if fallback and not refs.filter(job_id=fallback[0].job_id).exclude(pk=fallback[0].pk).exists():
        return fallback


def current_reference(grant, quest, *, job_id=None):
    from .visual_memory import Memory

    class ReferenceMemory(Memory):
        def refresh(self):
            pass

    now = timezone.now()
    tenant = grant.tenant
    if (not grant.all_stages or not grant.sync_role or not grant.scan_events or grant.expires and grant.expires <= now
            or not tenant.enabled or tenant.removing or not tenant.signature or not hints_enabled()
            or not quest.vmos_event or quest.until and quest.until <= now
            or "★" not in quest.difficulty and job_id is None):
        return
    memory = ReferenceMemory(tenant, {}, quest)
    if memory.game and memory.version:
        tiers, names, _ = _catalogue(tenant, quest)
        source = _source(memory, grant, tiers, names, now, exclude_job=job_id)
        if source and source[0].pk > 0:
            return source[0].pk


def _named_proposal(session, image, deadline):
    from drapo.registration import clean
    from .visual_memory import menu_vector, similar
    from .vmos_route import V08Identity

    memory, log = session.memory, session.log
    quest = memory.quest
    if (getattr(log, "trace_selection", False) is not True or log.round != "1"
            or session.phase != "event_run" or quest.unlock or "【" not in quest.difficulty):
        return
    identity = V08Identity(memory.signature)
    if image.shape != (1200, 540, 3) or not identity.owns(image):
        return
    cached = getattr(session, "named_teacher", None)
    if cached is None:
        session.tier_attempted = True
        job, grant = _authorized(log, memory)
        if any(row.get("access") == "locked" and clean(row["name"]) == clean(quest.difficulty)
               for report in job.tenant.activities.get("observations", []) if report["title"] == quest.jp
               for row in report["levels"]):
            return
        tiers, names, _ = _catalogue(job.tenant, quest)
        source = _source(memory, grant, tiers, names, job.created)
        if not source:
            memory.count("tier_no_source")
            return
        ref, tap, key = source
        teacher = cv.imdecode(np.frombuffer(ref.screenshot, np.uint8), cv.IMREAD_COLOR)
        if teacher is None or teacher.shape != image.shape or not identity.owns(teacher):
            return
        cached = session.named_teacher = (quest, tiers, names, ref, tap, key, teacher, menu_vector(teacher), grant.digest)
        session.tier_attempted = False
    target, tiers, names, ref, tap, key, teacher, vector, digest = cached
    if target != quest or not similar(vector, menu_vector(image), whole=True):
        return
    session.tier_attempted = True
    session.named_teacher = None
    _, grant = _authorized(log, memory)
    if grant.digest != digest or str(ref.job_id) not in grant.job_ids:
        return
    rule = dict(key=key, ref=ref.pk, log=log, deadline=deadline, grant=digest, teacher_job=str(ref.job_id))
    if not _named_geometry(quest, tiers, names, identity, image, ref, teacher, tap, {}, rule=rule) and monotonic() < deadline:
        return rule
    memory.count("tier_mismatch")


def propose(session, image):
    from .menu_session import MENU_MAX_AGE

    memory = session.memory
    miss = "tier_no_source"
    try:
        quest = memory.quest
        if (session.tier_attempted or not quest or not quest.vmos_event
                or not hints_enabled() or not memory.game or not memory.version):
            return
        deadline = min(session.until, session.frames[-1].at + MENU_MAX_AGE)
        if "★" not in quest.difficulty:
            return _named_proposal(session, image, deadline)
        if not badge_rows(image):
            return
        session.tier_attempted = True
        job, grant = _authorized(session.log, memory)
        tiers, names, _ = _catalogue(job.tenant, quest)
        source = _source(memory, grant, tiers, names, job.created)
        if source:
            ref, tap, token = source
            miss = "tier_mismatch"
            rule = dict(key=token, ref=ref.pk, log=session.log, deadline=deadline, grant=grant.digest)
            compare_tiers(job.tenant, quest, image, job.created, reference=ref, sample=ref.screenshot, tap=tap,
                          rule=rule, deadline=deadline)
            if "points" in rule and monotonic() < deadline:
                return rule
    except Exception:
        pass
    memory.count(miss)


def recheck(rule, image, memory):
    from .vmos_route import V08Identity

    def reject(reason):
        rule["rejection"] = reason
        return False

    for key in ("rejection", "stable_list", "stable_preview", "stable_table", "table_match"):
        rule.pop(key, None)
    try:
        if monotonic() >= rule["deadline"]:
            return reject("deadline")
        identity = V08Identity(memory.signature)
        table_match = False
        if "named" in rule:
            start, end, rows = rule["named"]
            if not identity.owns(image):
                return reject("role")
            if not same_menu(rows, image[start:end, 252:]):
                return reject("focus")
            if not same_menu(rule["preview"], menu_pixels(image)):
                return reject("body")
        else:
            checks = _stability(rule, image, identity)
            for key in ("role", "badges", "focus"):
                if not checks[key]:
                    return reject(key)
            if not checks["body"]:
                rule.update(stable_list=checks["stable_list"], stable_preview=checks["stable_preview"],
                            stable_table=checks["stable_table"])
                if checks["stable_preview"] is not True or checks["stable_table"] is not True:
                    return reject("body")
                table_match = True
        try:
            _, grant = _authorized(rule["log"], memory)
        except (ValueError, ObjectDoesNotExist):
            return reject("auth")
        if grant.digest != rule["grant"] or "teacher_job" in rule and rule["teacher_job"] not in grant.job_ids:
            return reject("auth")
        if not monotonic() < rule["deadline"]:
            return reject("deadline")
        if table_match:
            rule["table_match"] = True
        return True
    except Exception:
        return reject("error")
