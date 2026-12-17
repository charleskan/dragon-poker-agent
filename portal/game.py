"""Small, field-specific observations of JP inventory screens, never game input."""

import base64
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
import re

import cv2 as cv
import numpy as np

from drapo.quests import read
from drapo.registration import clean, recognize, Unrecognized
from drapo.strategies import SKILL_NAMES
from drapo.stamina import recognize as stamina

SAMPLES = Path("private/web-capture/setupA")
SP_NAMES = ("カード化UP2体", "スキル50%発動", "スキル絶対発動", "手札シャッフル3")
SKILL_IDS = ("card_up", "fifty", "absolute", "shuffle3")
FIELDS = (
    "level",
    "stp",
    "capacity",
    "gold",
    "stones",
    "paidStones",
    "power",
    "bag",
    "bagLimit",
    "hp",
    "maxHp",
    "exp",
    "nextExp",
    "materials",
    "deck",
    "sp",
)
NAMES = {"device": "雲手機", "import": "截圖辨認", "record": "實機紀錄", "manual": "手動紀錄"}


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record(profile, values, source, at=None):
    at = at or stamp()
    out = dict(profile)
    for key, value in values.items():
        if key not in FIELDS or value is None:
            continue
        if key in out and out[key]["at"] > at:
            continue
        out[key] = {"value": value, "source": source, "at": at}
    return out


def value(profile, key):
    return profile.get(key, {}).get("value")


def strategies(profile):
    from drapo.strategies import options
    from drapo.skills import fusion_templates

    sp = value(profile, "sp") or {}
    slots = sp.get("slots", []) if profile.get("sp", {}).get("source") != "manual" else []
    items = [slot.get("id") for slot in slots]
    return options(items, fusion="wcombo" in items and fusion_templates() is not None)


def modes(profile):
    return [row["id"] for row in strategies(profile) if row["enabled"]]


@lru_cache(maxsize=8)
def sample(name):
    return read(SAMPLES / (name + ".png"))


def similarity(image, ref, box, pixels=4):
    x, y, w, h = box
    original = cv.cvtColor(ref[y : y + h, x : x + w], cv.COLOR_BGR2GRAY)
    patch = cv.cvtColor(
        image[y - pixels : y + h + pixels, x - pixels : x + w + pixels], cv.COLOR_BGR2GRAY
    )
    _, maximum, _, (u, v) = cv.minMaxLoc(cv.matchTemplate(patch, original, cv.TM_CCOEFF_NORMED))
    return maximum if cv.absdiff(patch[v : v + h, u : u + w], original).mean() < 20 else 0.0


def page(image, identity):
    if not identity.owns(image):
        return None

    def match(key, *boxes):
        return all(similarity(image, sample(key), box) > 0.91 for box in boxes)

    if match("main", (43, 185, 66, 23), (296, 185, 66, 22), (119, 289, 136, 29)):
        return "deck"
    if match("spLatest", (205, 110, 130, 33), (9, 243, 137, 24), (378, 244, 132, 25)):
        return "sp"
    if match("cardA", (30, 762, 79, 28), (35, 856, 69, 31), (231, 752, 77, 43)):
        return "cards"
    if match("home", (204, 918, 132, 47), (28, 919, 110, 42), (388, 921, 121, 42)):
        return "home"
    return None


def thumbnail(patch):
    # Only these small re-encoded card portraits are exposed to members.
    ok, data = cv.imencode(".webp", patch, [cv.IMWRITE_WEBP_QUALITY, 81])
    if not ok:
        return None
    return "data:image/webp;base64," + base64.b64encode(data).decode("ascii")


def read_rows(patches, *, threshold=154):
    """Enlarge Japanese titles apart from the icons on the same line."""
    if not patches:
        return []
    canvas = np.full((1200, 1080, 3), 255, np.uint8)
    count = len(patches)
    for i, part in enumerate(patches):
        gray = np.min(part, axis=2)
        ink = np.uint8(np.clip((gray.astype("int16") - threshold) * 4 + 80, 0, 255))
        scale = min(5, 980 / ink.shape[1], (1060 / count) / ink.shape[0])
        ink = cv.resize(ink, None, fx=scale, fy=scale, interpolation=cv.INTER_CUBIC)
        h, w = ink.shape
        y = int((i + 0.5) * 1200 / count) - h // 2
        canvas[y : y + h, 40 : 40 + w] = cv.cvtColor(255 - ink, cv.COLOR_GRAY2BGR)
    grouped = [[] for _ in patches]
    for r in recognize(canvas):
        i = int((r["y"] + r["h"] / 2) * count / 1200)
        if 0 <= i < count and r["confidence"] >= 0.25:
            grouped[i].append((r["x"], r["text"]))
    return ["".join(text for _, text in sorted(row)) for row in grouped]


def parse_number(s):
    if re.fullmatch(r"(0|[1-9][0-9]{0,7})", s):
        return int(s)


def header(image, home=False, *, hud=None):
    """A layout-specific HUD reader can supply level, stones, slots and stamina."""
    result = {} if hud is None else dict(hud)
    rows = recognize(image)

    def number(x, y, w, h, minimum=0.65):
        candidates = [
            r["text"]
            for r in rows
            if x <= r["x"] < x + w
            and y <= r["y"] < y + h
            and r["confidence"] >= minimum
            and parse_number(r["text"]) is not None
        ]
        if len(candidates) == 1:
            return int(candidates[0])

    if hud is None:
        result["level"] = number(43, 51, 58, 16)
        if not home:
            result["stones"] = number(447, 50, 78, 16)
        total = stamina(image)
        if total:
            result["stp"], result["capacity"] = total
    result["gold"] = number(449, 31, 79, 19)
    result["materials"] = number(442, 66, 85, 17)
    if home:
        result["power"] = number(311, 422, 84, 32)
        # Single glyphs (notably zero) can be scored low. Require both
        # independent displays to agree, including when their value is 0.
        owned = number(460, 765, 63, 20, 0.25)
        if hud is None:
            result["stones"] = owned if number(447, 50, 78, 16, 0.25) == owned else None
        if owned is not None and result.get("stones") == owned:
            paid = number(460, 785, 63, 22, 0.25 if owned == 0 else 0.65)
            if paid is not None and paid <= owned:
                result["paidStones"] = paid
        # Extra numbers are optional. Never infer a missing reading from a maximum.
        cuts = {}
        if hud is None:
            cuts["bag", "bagLimit"] = image[70:89, 38:130]
        cuts["hp", "maxHp"] = image[37:55, 245:398]
        cuts["exp", "nextExp"] = image[55:72, 251:392]
        for group, raw in zip(cuts, read_rows(cuts.values())):
            raw = raw.rstrip("_.")
            if re.fullmatch(r"[0-9]{1,5}/[1-9][0-9]{0,5}", raw):
                a, b = map(int, raw.split("/"))
                if a <= b and b >= 1:
                    result[group[0]], result[group[1]] = a, b
    return {k: v for k, v in result.items() if v is not None}


def active_tab(im, sp=False):
    y = 171 if sp else 111
    points = (66, 175, 275, 385, 486) if sp else (72, 174, 273, 370, 461)
    matches = []
    for index, x in enumerate(points):
        zone = im[y - 8 : y + 20, x - 38 : x + 39].astype("int16")
        b, g, r = cv.split(zone)
        if ((r > 105) & (r > b + 70) & (r > g + 55)).mean() > 0.2:
            matches.append(index + 1)
    return matches[0] if len(matches) == 1 else None


def sp_data(im, *, live=False):
    tab = active_tab(im, True)
    if tab is None:
        raise Unrecognized("未能確認主 SP 卡組編號。")
    reference = None if live else sample("spLatest")
    ys = (304, 479, 654, 830, 1005)
    labels = read_rows([im[y - 3 : y + 20, 142:396] for y in ys])
    checks = read_rows([im[y - 6 : y + 25, 130:402] for y in ys], threshold=168) if live else []
    slots = []
    for i, (y, name) in enumerate(zip(ys, labels)):
        row = {"slot": i + 1, "id": "unknown", "name": None}
        if live:
            if name and clean(name).upper() == clean(checks[i]).upper():
                for key, expected in SKILL_NAMES.items():
                    if clean(name).upper() == clean(expected).upper():
                        row.update(id=key, name=expected)
        elif similarity(im, reference, (30, 1016, 68, 39)) > 0.94 and i == 4 and not name:
            row.update(id="empty", name="未裝備")
        else:
            for j, refy in enumerate(ys[:4]):
                band = im[y - 7 : y + 24, 135:310]
                template = reference[refy - 1 : refy + 19, 144:264]
                if cv.minMaxLoc(cv.matchTemplate(band, template, cv.TM_CCOEFF_NORMED))[1] > 0.947:
                    row.update(id=SKILL_IDS[j], name=SP_NAMES[j])
                    break
            if row["id"] == "unknown" and name and len(name) <= 33:
                row["name"] = name
                if clean(name).upper() == SKILL_NAMES["wcombo"]:
                    # Two independently sized reads must agree on the complete SP name.
                    enlarged = cv.resize(
                        im[y - 6 : y + 25, 130:402], None, fx=4, fy=4, interpolation=cv.INTER_CUBIC
                    )
                    if any(
                        clean(r["text"]).upper() == SKILL_NAMES["wcombo"] for r in recognize(enlarged)
                    ):
                        row.update(id="wcombo", name=SKILL_NAMES["wcombo"])
            if i < 4 and row["name"]:
                row["thumb"] = thumbnail(im[y + 17 : y + 137, 24:103])
        slots.append(row)
    return dict(index=tab, slots=slots)


def deck_offset(im):
    b, g, r = cv.split(im[337:1060, 527:534].astype("int16"))
    line = ((b + g) / 2 - r).mean(1)
    yy = np.flatnonzero(line > 38)
    if len(yy) < 5 or np.ptp(yy) > 37:
        return None
    return max(0, min(1048, (np.mean(yy) + 337 - 355) * 1048 / 695))


def markers(im):
    template = cv.cvtColor(sample("main")[360:387, 398:478], cv.COLOR_BGR2GRAY)
    band = cv.cvtColor(im[323:1062, 390:511], cv.COLOR_BGR2GRAY)
    scores = cv.matchTemplate(band, template, cv.TM_CCOEFF_NORMED)
    found = {}
    offset = deck_offset(im)
    if offset is None:
        return found
    while True:
        _, best, _, (x, y) = cv.minMaxLoc(scores)
        if best < 0.91:
            break
        scores[max(0, y - 22) : y + 23, :] = -1
        y = y + 323 - 21
        target = y + offset
        slot = 0 if abs(target - 339) < 29 else round((target - 536) / 131.65) + 1
        expected = 339 if slot == 0 else 536 + (slot - 1) * 131.65
        if (
            x not in range(5, 12)
            or abs(target - expected) > 29
            or not 0 <= slot < 13
            or y < 325
            or y > 952
        ):
            continue
        if slot in found:
            return {}
        found[slot] = y
    return found


def split_card(above, below):
    """Try an obscured row only when adjacent screens agree on its position.

    The bottom nav fades the title in one image. The next image still shows
    the portrait and its row controls. Never fabricate the missing pixels.
    """
    first, prev_y = above
    second, next_y = below
    title_y, portrait_y = prev_y + 132, next_y - 132
    if not (1059 <= title_y <= 1064 and 285 <= portrait_y <= 318):
        return
    if similarity(first, second, (30, 180, 449, 100)) < 0.985:
        return
    button = first[prev_y + 64 : prev_y + 111, 395:488]
    region = second[portrait_y + 54 : portrait_y + 116, 383:498]
    if cv.matchTemplate(region, button, cv.TM_CCOEFF_NORMED).max() < 0.95:
        return
    art = second[324 : portrait_y + 118, 24:101]
    if art.std() < 18:
        return
    line = np.min(first[title_y : title_y + 6, 134:306], axis=2)
    ink = np.flatnonzero((line > 127).sum(0) > 1)
    if len(ink) < 18 or ink[0] > 11 or ink[-1] >= 151:
        return
    # Normalize each line of the fading text separately. Require a complete
    # name and rarity, plus agreement from multiple crops of the same title.
    parts = []
    for start, end in ((-1, 12), (0, 12), (-1, 13), (0, 13), (-2, 13)):
        buf = first[title_y + start : title_y + end, 134 : 134 + ink[-1] + 19]
        high = np.percentile(np.min(buf, axis=2), 96, axis=1)
        scale = (235 / np.maximum(32, high))[:, None, None]
        buf = np.minimum(255, buf.astype("float32") * scale).astype("uint8")
        parts.append(cv.copyMakeBorder(buf, 3, 5, 2, 7, cv.BORDER_CONSTANT, value=0))
    words = read_rows(parts, threshold=155)
    matches = {
        m.groups() for s in words if (m := re.fullmatch(r"([ぁ-ヿ一-鿿]{2,10})\(([A-Z]{1,5})\)", s))
    }
    if len(matches) != 1:
        return
    name, rarity = matches.pop()
    if sum(s.startswith(name) and rarity in s[len(name) :] for s in words) < 3:
        return
    return dict(name=name, rarity=rarity, thumb=thumbnail(art), review=True, partial=True)


def deck_data(images, *, locate=None):
    seen = {}
    tabs = set()
    for im in images:
        tabs.add(active_tab(im))
        for k, y in (locate or markers)(im).items():
            if k not in seen or abs(645 - y) < abs(645 - seen[k][1]):
                seen[k] = (im, y)
    if None in tabs or len(tabs) != 1 or not seen:
        raise Unrecognized("請提供相同主卡組的清晰畫面，需看見卡片列表及右側捲軸。")
    slots = [{"slot": i, "name": None} for i in range(13)]
    positions = sorted(seen.items())
    for start in range(0, len(positions), 7):
        batch = positions[start : start + 7]
        names = read_rows([im[y - 3 : y + 19, 137:387] for _, (im, y) in batch], threshold=175)
        check = read_rows([im[y - 2 : y + 18, 137:381] for _, (im, y) in batch], threshold=163)
        for (slot, (im, y)), name, alternate in zip(batch, names, check):
            item = slots[slot]
            m = re.fullmatch(r"(.{1,28})[(]([A-Z]{1,5})[)]", name)
            if m:
                item.update(name=m[1], rarity=m[2])
            elif name and len(name) <= 28:
                item.update(name=name)
            if not m or name != alternate:
                item["review"] = True
            item["thumb"] = thumbnail(im[y + 2 : y + 118, 24:101])
    if len(seen) == 12:
        missing = next(i for i in range(13) if i not in seen)
        if 2 <= missing <= 11:
            partial = split_card(seen[missing - 1], seen[missing + 1])
            if partial:
                slots[missing].update(partial)
    return dict(index=tabs.pop(), slots=slots)


def observe(images, identity):
    by_page = {}
    for im in images:
        kind = page(im, identity)
        if kind not in ("home", "deck", "sp"):
            raise Unrecognized("畫面不屬於這個角色，或未能辨認首頁、主卡組和 SP 裝備。")
        by_page.setdefault(kind, []).append(im)
    out = {}
    if "home" in by_page:
        out.update(header(by_page["home"][-1], True))
    if "deck" in by_page:
        out["deck"] = deck_data(by_page["deck"])
    if "sp" in by_page:
        out["sp"] = sp_data(by_page["sp"][-1])
    if not out:
        raise Unrecognized("沒有讀到可用資料。")
    return out
