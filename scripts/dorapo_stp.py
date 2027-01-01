import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from math import ceil
from pathlib import Path
from tempfile import NamedTemporaryFile
from unicodedata import category, normalize
from urllib.parse import urlsplit
from uuid import UUID, uuid5

import cv2 as cv
import httpx
import numpy as np

from drapo.skills import SkillReader
from drapo.stamina import text_lines
from drapo.trial import REFILL_DISMISSALS, REFILL_PRECHECKS
from drapo.vision import Reader
from portal.scan_stars import badge_rows
from portal.vmos import Inventory, device_digest, device_key
from portal.vmos_hud import menu_header, read_stats
from scripts.vmos_preflight import load_keys

READER = Path(__file__).resolve().parents[1] / "Drapo.app/Contents/MacOS/ReadText"


class Halt(Exception):
    pass


def require(test, why):
    if not test:
        raise Halt(why)


def save(path, state):
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temp:
        json.dump(state, temp)
        temp.flush()
        os.fsync(temp.fileno())
    Path(temp.name).replace(path)


def decode(data):
    frame = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
    require(frame is not None and frame.shape == (1200, 540, 3), "screen_size")
    return frame


def matches(a, b, threshold):
    return cv.matchTemplate(a, b, cv.TM_CCOEFF_NORMED)[0, 0] > threshold


def read(frame, digits=False):
    data = cv.imencode(".png", frame)[1].tobytes()
    try:
        return text_lines(data, reader=READER, digits=digits)
    except subprocess.TimeoutExpired:
        return text_lines(data, reader=READER, digits=digits, timeout=10)


def balance(frame):
    stats = read_stats(frame)
    stones = stats.get("stones")
    require(type(stones) is int, "stones_unclear")
    if "stp" in stats:
        return dict(stp=stats["stp"], maximum=stats["capacity"], stones=stones)
    strip = frame[82:98, 182:298]
    for contrast in (False, True):
        bands = []
        for channel in (1, 0, 2):
            band = strip[:, :, channel]
            if contrast:
                bg = np.percentile(band, 40, axis=1, keepdims=True)
                band = np.clip((band - bg - 12) * 2.6, 0, 255)
            part = np.pad(np.uint8(255 - band), ((6, 6), (12, 12)), constant_values=255)
            bands.append(cv.resize(part, None, fx=6, fy=6, interpolation=cv.INTER_CUBIC))
        readings = {}
        for row in read(np.vstack(bands), True):
            value = row["text"].replace(" ", "")
            if not row["confidence"] > .8 or not re.fullmatch(r"(?:0|[1-9][0-9]{0,3})/[1-9][0-9]{0,3}", value):
                continue
            y, h = row["y"], row["h"]
            band = y // 400
            if not (0 <= y < y + h < 1200 and (y + h) // 400 == band) or band in readings:
                break
            readings[band] = value
        else:
            if len(readings) >= 2 and len(set(readings.values())) == 1:
                current, maximum = map(int, next(iter(readings.values())).split("/"))
                return dict(stp=current, maximum=maximum, stones=stones)
    raise Halt("stp_unclear")


def norm(value):
    return re.sub(r"[\W_]", "", value)


def _named_rows(stages, lines):
    levels = {}
    for stage in stages:
        if stage.get("event") and stage.get("level"):
            levels.setdefault(norm(stage["level"]), []).append(stage)
    visible = [r for r in lines if 245 < r["y"] < 1048]
    whole = [norm(r["text"]) for r in visible]
    right = [r for r in lines if r["x"] > 244 and 155 < r["y"] < 1098]
    groups = []
    for r in sorted((r for r in visible if r["x"] > 244), key=lambda r: r["y"]):
        if not groups or r["y"] - groups[-1][-1]["y"] > 8:
            groups.append([])
        groups[-1].append(r)
    names = {}
    blocked = {name for name in levels if whole.count(name) > 1}
    for group in groups:
        if len(group) != 2:
            continue
        a, b = sorted(group, key=lambda r: r["x"])
        name = norm(a["text"] + b["text"])
        if name in levels:
            names.setdefault(name, []).append((a, b))
            blocked.update(norm(r["text"]) for r in group if norm(r["text"]) in levels)
    titles = {norm(stage.get("title") or "") for name in set(names) | {norm(r["text"]) for r in right}
              for stage in levels.get(name, ())}
    titles.update({norm(s.get("title") or "") for s in stages if s.get("event")}
                  & {norm(r["text"]) for r in right if r["y"] <= 245})
    joined = dict.fromkeys(names.keys() | blocked)
    for name, pairs in names.items():
        if name in whole or len(pairs) != 1 or len(levels[name]) != 1:
            continue
        stage, = levels[name]
        title = norm(stage.get("title") or "")
        a, b = pairs[0]
        if (not title or titles != {title} or not name.startswith(title) or name == title
                or stage.get("expired") or stage.get("unlock") or "★" in stage["level"]
                or type(stage.get("stp")) is not int or not 0 <= stage["stp"] < 10000
                or any(not norm(r["text"]) or norm(r["text"]) in levels for r in (a, b))
                or any(not (0 < r.get("w", 0) < 540 - r["x"] and 8 <= r.get("h", 0) <= 32) for r in (a, b))
                or abs(a["y"] - b["y"]) > 5 or 2 * max(a["h"], b["h"]) > 3 * min(a["h"], b["h"])
                or a["x"] >= b["x"] or not -6 <= b["x"] - a["x"] - a["w"] <= 10
                or a["x"] + a["w"] >= b["x"] + b["w"]):
            continue
        try:
            if stage.get("until") is not None and datetime.fromisoformat(stage["until"]) <= datetime.now(timezone.utc):
                continue
        except (TypeError, ValueError):
            continue
        prices = [r for r in right if 35 < r["y"] - a["y"] < 66 or 35 < r["y"] - b["y"] < 66]
        if len(prices) != 1 or not all(35 < prices[0]["y"] - r["y"] < 66 for r in (a, b)):
            continue
        price, = prices
        band = [r for r in right if 35 < price["y"] - r["y"] < 66]
        if len(band) != 2:
            joined.update({norm(r["text"]): None for r in band if norm(r["text"]) in levels})
            continue
        if re.fullmatch(rf"STP最大{stage['stp']}消費(?:全[1-9][0-9]*戦|\(全[1-9][0-9]*戦\)|（全[1-9][0-9]*戦）)",
                        re.sub(r"\s+", "", price["text"])):
            joined[name] = max((a, b), key=lambda r: r["w"])
    return levels, joined


_BATTLES = r"(?:\s*(?:全[0-9]+戦|\(全[0-9]+戦\)|（全[0-9]+戦）))?"
_PRICE = re.compile(r"STP\s*(?:最大)?\s*(0|[1-9][0-9]{0,3})\s*消費" + _BATTLES)
_DAMAGED_PRICE = re.compile(r"STP\s*最大\s*[\]］]([0-9]{1,3})\s*消費" + _BATTLES)


def _price_slot(lines, anchor, *, cropped=False):
    slot = []
    for row in lines:
        x, y = row["x"], row["y"]
        if cropped:
            x, y = 272 + x*147/540, 185 + y*913/1200
        if x > 244 and 5 < y-anchor < 36:
            slot.append((row["text"].strip(), round(x), round(y)))
    return slot


def _consistent_fragments(full, crop, price, *clear):
    def missing_letter(c):
        return (category(c) == "Lo" and not c.isnumeric() and ("ぁ" <= c <= "ヺ" or "一" <= c <= "鿿")
                and c not in "元円圓銭石龍竜万千億兆有償購入払還売買換費金額返戻課料代替取引消使用支出加減不足無料券点枚全戦")

    battles = {m[1] for text in (full, crop, *clear) if (m := re.search(r"全([0-9]+)戦", text))}
    if len(battles) > 1 or any(n.startswith("0") for n in battles):
        return False
    seen = set()
    letter = False
    bracket = False
    for text, cropped in ((full, False), (crop, True)):
        m = re.fullmatch(rf"STP\s*最大\s*(.{{{len(price)}}})\s*(.?費)" + _BATTLES, text)
        if not m:
            return False
        if m[2] != "消費" and (cropped or m[2] != "費" and not missing_letter(m[2][0])):
            return False
        digits = closing = False
        for i, c in enumerate(m[1]):
            if c == price[i]:
                digits = True
                seen.add(i)
            elif category(c) == "Pe" and not closing:
                closing = bracket = True
            elif not letter and missing_letter(c):
                letter = True
            else:
                return False
        if not digits:
            return False
    return bracket and len(seen) >= max(1, len(price)-1)


def _red_price(frame, anchor, full, crop, red, zoom=None):
    if len(full) != 1 or len(crop) != 1:
        return
    complete = _PRICE.fullmatch(full[0][0])
    damaged = _DAMAGED_PRICE.fullmatch(crop[0][0])
    if not damaged and (zoom is None or complete):
        return
    b, g, r = cv.split(frame[anchor+5:anchor+36, 321:383])
    if np.count_nonzero((r >= 130) & (cv.subtract(r, cv.max(b, g)) >= 42)) < 8:
        return
    median = []
    if not complete:
        text = full[0][0]
        if (zoom is None or not text.startswith("STP") or damaged and "消費" in text
                or re.search(r"円|\d\s+\d|\d$", text)
                or any(category(c) in ("Sc", "Sm", "Pd", "Po") for c in text)):
            return
        median = _price_slot(read(cv.medianBlur(zoom, 3)), anchor, cropped=True)
        if len(median) != 1 or not (complete := _PRICE.fullmatch(median[0][0])):
            return
        if damaged:
            amount = re.fullmatch(r"STP\s*(?:最大)?\s*([0-9]+)\s*([^\d\s]?)費" + _BATTLES, text)
            if (amount and amount[1] != complete[1]
                    and (not amount[2] or category(amount[2]) == "Lo" and not amount[2].isnumeric())):
                return
    if damaged:
        if complete[1][1:] != damaged[1]:
            return
        channel = _price_slot(red(), anchor, cropped=True)
    else:
        channel = _price_slot(read(frame[:, :, 2]), anchor)
    if len(channel) != 1:
        return
    check = _PRICE.fullmatch(channel[0][0])
    if not check or check[1] != complete[1]:
        return
    if not damaged and not _consistent_fragments(full[0][0], crop[0][0], check[1], check[0], complete[0]):
        return
    _, xs, ys = zip(full[0], crop[0], channel[0], *median)
    if 272 <= min(xs) <= max(xs) < 419 and max(xs)-min(xs) <= 8 and max(ys)-min(ys) <= 5:
        if not damaged:
            return anchor, complete[1], xs, ys, "full_red"
        return anchor, complete[1], xs, ys


def tier_hits(frame, stages, lines, *, for_stage=None, selection=None):
    levels, joined = _named_rows(stages, lines)
    labels = [r for r in lines if 244 < r["x"] and 155 < r["y"] < 1098]
    rows = [(norm(r["text"]), r["y"]) for r in labels]
    badges = badge_rows(frame)
    missing = [(cy, badge) for cy, badge in badges if not any(
        16 < cy - y < 52 and (s in levels or s + norm(badge) in levels) for s, y in rows)]
    if missing:
        crop = frame[185:1098, 252:]
        zoom = read(cv.resize(crop, None, fx=2, fy=2, interpolation=cv.INTER_CUBIC))
        for cy, badge in missing:
            parts = sorted((r for r in zoom if 16 < cy - 185 - r["y"] * len(crop) / 1200 < 52),
                           key=lambda r: r["x"])
            title = "".join(r["text"] for r in parts)
            if parts and norm(title + badge) in levels:
                r = parts[0]
                labels.append(dict(text=title, x=round(252 + r["x"] * 288 / 540),
                                   y=round(185 + r["y"] * len(crop) / 1200),
                                   w=round(r["w"] * 288 / 540), h=round(r["h"] * len(crop) / 1200)))
    strip = frame[185:1098, 272:419]
    price_zoom = cv.resize(strip, None, fx=2, fy=2, interpolation=cv.INTER_CUBIC)
    costs = read(price_zoom)
    amounts = rows + [(norm(r["text"]), r["y"] * len(strip) / 1200 + 185) for r in costs]
    channel = None

    def red():
        nonlocal channel
        if channel is None:
            channel = read(cv.resize(strip[:, :, 2], None, fx=2, fy=2, interpolation=cv.INTER_CUBIC))
        return channel

    hits = []
    headings = [(norm(r["text"]), r) for r in labels if norm(r["text"]) not in joined]
    headings.extend((name, r) for name, r in joined.items() if r is not None)
    for name, label in sorted(headings, key=lambda pair: pair[1]["y"]):
        y = label["y"]
        candidates = levels.get(name)
        stars = [(cy, badge) for cy, badge in badges if 16 < cy - y < 52]
        ranked = False
        if not candidates and len(stars) == 1:
            cy, badge = stars[0]
            candidates = levels.get(name + norm(badge))
            ranked = True
        if not candidates or len(candidates) != 1:
            continue
        stage = candidates[0]
        item = dict(id=stage["id"], level=stage["level"][:80])
        anchor = cy if ranked else y + 30
        if selection is not None:
            if ranked and stage["level"].endswith(" " + badge):
                selection.append((stage["id"], anchor, "badge"))
            elif not ranked and not stars and "★" not in stage["level"] and "★" not in label["text"]:
                selection.append((stage["id"], anchor, "label"))
        if ranked:
            full = _price_slot(lines, cy)
            crop = _price_slot(costs, cy, cropped=True)
            prices = {int(m[1]) for s, _, _ in full + crop if (m := _PRICE.fullmatch(s))}
            if prices and prices != {stage["stp"]} or not prices and for_stage is None:
                continue
            if not prices or any(not _PRICE.fullmatch(s) and re.search(r"STP|消費", norm(s)) for s, _, _ in full + crop):
                if (for_stage is not None and stage["id"] != for_stage
                        or sum(b == badge for _, b in badges) != 1
                        or sum(16 < cy-r["y"] < 52 for _, r in headings) != 1
                        or name != norm(stage["level"].rpartition(" ")[0])):
                    continue
                proof = _red_price(frame, cy, full, crop, red, None if prices else price_zoom)
                if not proof or int(proof[1]) != stage["stp"]:
                    continue
                label = dict(label, price_check=(stage["id"], name, badge, proof))
                if not prices:
                    label["price_anchor"] = cy
                    prices = {int(proof[1])}
        else:
            prices = {int(m[1]) for s, y2 in amounts if 5 < y2 - anchor < 36
                      and (m := re.fullmatch(r"STP(?:最大)?([0-9]+)消費(?:全[0-9]+戦)?", s))}
        if prices == {stage["stp"]}:
            item["stp"] = stage["stp"]
        elif name in joined:
            continue
        if ranked:
            if "stp" not in item or not stage["level"].endswith(" " + badge):
                continue
            item.update(stars=badge, y=cy)
        clears = [int(m[1]) for s, y2 in rows if 36 < y2 - anchor < 72 and (m := re.fullmatch(r"クリアー?回数([0-9]+)回", s))]
        if len(clears) == 1:
            item["clears"] = clears[0]
        if len(item) > 2:
            hits.append((item, label))
    ids = [v["id"] for v, _ in hits]
    positions = [v["y"] for v, _ in hits if "y" in v]
    return [(v, r) for v, r in hits if ids.count(v["id"]) == 1
            and ("y" not in v or positions.count(v["y"]) == 1)]


def visible_tiers(frame, stages, lines=None):
    return [v for v, _ in tier_hits(frame, stages, read(frame) if lines is None else lines)][:10]


def _refill_checks(rows):
    body = "\n".join(r["text"] for r in rows if 540 < r["y"] < 600)
    panel = "\n".join(r["text"] for r in rows if 490 < r["y"] < 711)
    checks = {}
    if re.search(r"[竜龍]石", body):
        checks["stone_unit"] = True
    if re.search(r"スタミナ(?:を|の)?(?:全)?回復", body):
        checks["stamina_refill"] = True
    if re.search(r"商品|ショップ|購入|販売|パック|ガチャ|交換|ストア", panel):
        checks["product"] = True
    if re.search(r"復活|蘇生|コンティニュー|再挑戦", panel):
        checks["revival"] = True
    if re.search(r"[¥￥$＄€£円]|決済|課金|有償|支払|チャージ|Google Play", panel):
        checks["payment"] = True
    if re.search(r"[.,．，][ \t]*\d", panel):
        checks["decimal"] = True
    if re.search(r"[+＋−－-][ \t]*\d", panel):
        checks["signed_price"] = True
    other_unit = "payment" in checks or re.search(r"無料|チケット|コイン|メダル|枚", panel)
    if len(re.findall(r"\d+", panel)) > 1 or ("stone_unit" in checks and other_unit):
        checks["mixed_price"] = True
    if (re.search(r"[竜龍]石を?[ 　]*[1１][ 　]*個", body)
            and checks.keys().isdisjoint(("mixed_price", "decimal", "signed_price", "product", "revival"))):
        checks["single_stone"] = True
    return checks


def _literal(text):
    return re.sub(r"\s+", "", normalize("NFKC", text))


def _free_panel(panel):
    if not 6 <= len(panel) <= 8 or not (490 < panel[0]["y"] < 550 and 600 < panel[-4]["y"] < 620
            and 620 < panel[-3]["y"] < 645 and all(640 < r["y"] < 711 for r in panel[-2:])):
        return False
    body = panel[1:-4]
    if not all(540 < r["y"] < 600 for r in body):
        return False
    text = "\n".join(r["text"] for r in body)
    return bool(re.fullmatch(
        r"[1１]日全回復無料[!！、。:：]?\n?(?:残り[1１]回|（残り[1１]回）|\(残り[1１]回\))"
        r"[!！、。]?\n?スタミナを全回復させて[、。]?", re.sub(r"[ \t　]", "", text)))


def _inspect_refill(rows):
    checks = _refill_checks(rows)
    mode = _named_panel(rows, True)
    panel = [_literal(r["text"]).rstrip("。、?") for r in rows if 490 < r["y"] < 711]
    text = "\n".join(panel)
    units = sum(bool(re.search(pattern, text)) for pattern in ("無料", "チケット", "[竜龍]石", "コイン", "メダル"))
    flags = dict(
        panel_title=panel.count("スタミナ不足") == 1,
        panel_buttons=panel.count("YES") == panel.count("NO") == 1,
        start_pair=panel.count("ダンジョンを開始します") == panel.count("よろしいですか") == 1,
        extra_rows=len(panel) > 7 and mode != "free",
        free_unit="無料" in text, ticket_unit="チケット" in text,
        free_body=mode == "free",
        ticket_body="全回復チケット1枚でスタミナを全回復させて" in panel,
        other_price=units > 1 or "payment" in checks,
        named_panel=mode,
    )
    if flags["free_unit"]:
        body = "\n".join(_literal(r["text"]) for r in rows if 540 < r["y"] < 600)
        flags.update(free_daily="1日全回復無料" in body, free_remaining="残り1回" in body,
                     free_restore="スタミナを全回復させて" in body,
                     free_legacy=all(sum(low < r["y"] < high and norm(r["text"]) == value for r in rows) == 1
                                     for low, high, value in ((540, 575, "1日全回復無料残り1回"),
                                                              (575, 600, "スタミナを全回復させて"),
                                                              (600, 620, "ダンジョンを開始します"),
                                                              (620, 645, "よろしいですか"))))
    checks.update({key: True for key, present in flags.items() if present})
    return checks


def _named_panel(rows, refill):
    panel = sorted((r for r in rows if 490 < r["y"] < 711), key=lambda r: (r["y"], r.get("x", 0)))
    text = [_literal(r["text"]).rstrip("。、?") for r in panel]
    if not text or text[0] != "スタミナ不足" or sorted(text[-2:]) != ["NO", "YES"]:
        return False
    body = text[1:-2]
    if not refill:
        return body == ["スタミナがありません", "スタミナを回復させますか"]
    if body[-2:] != ["ダンジョンを開始します", "よろしいですか"]:
        return False
    if _free_panel(panel):
        return "free"
    return (len(body) == 4 and re.fullmatch(r"全回復チケット残り[1-9][0-9]*枚", body[0])
            and not re.search(r"\d\s+\d", panel[1]["text"])
            and body[1] == "全回復チケット1枚でスタミナを全回復させて")


def _check_named_header(image, rows, stage, stages, state, diagnostics, source):
    joined = set()

    def reject(reason):
        if diagnostics is not None:
            diagnostics.update(header_source=source, header_status=reason, header_joined=bool(joined))
        raise Halt("need_full_stage_name")

    bands = {"preview": (150, 190), "departure": (108, 142)}
    level = _literal(stage["level"])
    suffix = re.fullmatch(r"([^【】]+)【([^【】]+)】", level)
    forms = {level}
    single = re.escape(level)
    if suffix:
        main, grade = suffix.groups()
        forms.add(main + grade)
        forms.update(main + left + grade + right for left, right in ("「」", "〔〕", "()", "[]", "〈〉", "《》", "『』"))
        single = re.escape(main) + r"[【「〔(\[〈《『]?" + re.escape(grade) + r"[】」〕)\]〉》』]?"
    levels = {norm(_literal(s.get("level") or "")) for s in stages} - {""}

    def select(parts):
        candidates = [(band, text) for band, text in parts if norm(text) in levels]
        if len(candidates) > 1:
            reject("multiple")
        if candidates:
            band, text = candidates[0]
            if text not in forms and (band in joined or not re.fullmatch(single, text)):
                if norm(text) != norm(level):
                    reject("other_level")
                if text.startswith(tuple(forms)):
                    reject("trailing")
                if suffix and text.startswith(main) and grade in text[len(main):]:
                    if text.endswith(grade) and not any(c in "【「〔([〈《『" for c in text[len(main):-len(grade)]):
                        reject("separator")
                    reject("wrap_conflict")
                reject("symbol_conflict")
            if state.get("header_band", band) != band:
                reject("other_band")
            return band

    hint = select((band, _literal(r["text"])) for band, (start, end) in bands.items()
                  for r in rows if start <= r["y"] + r.get("h", 0)/2 < end)
    parts = []
    partial_pair = False
    for band, (start, end) in bands.items():
        if hint and hint != band:
            continue
        header = cv.resize(image[start:end, 88:445], None, fx=2, fy=2, interpolation=cv.INTER_CUBIC)
        lines = read(header)
        labels = [_literal(r["text"]) for r in lines]
        if len(labels) > 1 and sum(norm(text) in levels for text in labels) == 1:
            reject("trailing")
        if len(lines) == 2 and all(labels) and not any(norm(text) in levels for text in labels):
            partial_pair |= any(text in form for text in labels for form in forms)
            a, b = sorted(lines, key=lambda r: r.get("x", 0))
            if (all(0 < r.get("x", 0) < r["x"]+r.get("w", 0) < 540
                    and 0 < r.get("y", 0) < r["y"]+r.get("h", 0) < 1200 for r in lines)
                    and 0 <= (b["x"]-a["x"]-a["w"])*357/540 <= 10
                    and max(a["y"], b["y"]) < min(a["y"]+a["h"], b["y"]+b["h"])
                    and abs(a["y"]-b["y"])*(end-start)/1200 <= 5
                    and abs(a["y"]+a["h"]-b["y"]-b["h"])*(end-start)/1200 <= 5):
                labels = [_literal(a["text"]) + _literal(b["text"])]
                joined.add(band)
        parts.extend((band, text) for text in labels)
    found = select(parts)
    if not found:
        if not parts:
            reject("empty")
        if partial_pair:
            reject("partial_pair")
        reject("fragment" if any(text and text in form for _, text in parts for form in forms) else "unknown")
    state["header_band"] = found


def choose(frame, base, stage, stages, state, diagnostics=None, *, recheck=False, inspect_refill=False):
    rows = read(frame)
    prefix, _, stars = stage["level"].rpartition(" ")
    ranked = bool(re.fullmatch(r"(?:[金銀]★[1-9][0-9]*)+", stars))
    sent = state["sent"]
    named = state.get("named_shortage")
    retreat = sent in (["decline"], ["decline", "cancel"])
    offset = 2 if sent[:2] == ["decline", "cancel"] else 1 if sent[:1] == ["decline"] else 0
    route = sent[offset:]

    def find(label, low, high, source=None):
        if source is None:
            source = rows
        hits = [r for r in source if low < r["y"] < high and norm(r["text"]) == norm(label)]
        return hits[0] if len(hits) == 1 else None

    def ordinary(source):
        return (find("スタミナ不足", 490, 550, source) and find("スタミナがありません", 560, 601, source)
                and find("スタミナを回復させますか", 598, 637, source))

    def named_header(image):
        header = cv.resize(image[150:190, 88:445], None, fx=2, fy=2, interpolation=cv.INTER_CUBIC)
        lines = read(header)
        hits = sum(norm(r["text"]) == norm(stage["level"]) for r in lines)
        return hits == 1 if state.get("seek_shortage") else hits > 0

    if named:
        require(sent in ([], ["shortage"]), "unexpected_transition")
        if inspect_refill and diagnostics is not None:
            diagnostics["refill_checks"] = _inspect_refill(rows)
        if not sent and not recheck:
            original = read(base)
            require(ordinary(original) and _named_panel(original, False)
                    and matches(frame[125:1070], base[125:1070], .96), "unrecognized_shortage")
            _check_named_header(base, original, stage, stages, state, diagnostics, "base")
        panel = _named_panel(rows, bool(sent))
        require(panel, "unrecognized_refill" if sent else "unrecognized_shortage")
        rows = [dict(r, text=_literal(r["text"])) for r in rows]
        require(find("スタミナ不足", 490, 550), "unrecognized_shortage")

    if state.get("seek_shortage"):
        title, level = norm(stage["title"]), norm(stage["level"])
        require(stage.get("event") and "★" not in stage["level"] and title and level.startswith(title)
                and level != title and sum(norm(s.get("level") or "") == level for s in stages) == 1,
                "need_full_stage_name")
        if not sent:
            require(ordinary(rows) and matches(frame[125:1070], base[125:1070], .96)
                    and ordinary(read(base)) and named_header(base), "unrecognized_shortage")

    if retreat:
        require(ranked and prefix.startswith(stage["title"]) and ordinary(read(base)), "stage_changed")

    if find("スタミナ不足", 490, 550):
        if ranked:
            header = [norm(r["text"]) for r in read(frame[150:225, 88:445])]
            require(norm(stage["title"]) in header, "stage_changed")
        elif named:
            _check_named_header(frame, rows, stage, stages, state, diagnostics, "fresh" if recheck else "live")
        else:
            require(named_header(frame), "stage_changed")
        yes, no = find("YES", 640, 711), find("NO", 640, 711)
        require(yes and no and no["x"] < 240 < yes["x"] and abs(yes["y"] - no["y"]) < 12,
                "unrecognized_shortage")
        if ranked and not sent:
            require(prefix.startswith(stage["title"]) and ordinary(rows) and ordinary(read(base))
                    and matches(frame[125:1070], base[125:1070], .96), "unrecognized_shortage")
            return "decline", no
        if ranked:
            require(route in (["tier", "intro"], ["tier", "intro", "shortage"])
                    and state.get("level") == stage["level"] and state.get("subtitle") in header, "stage_changed")
        if find("ダンジョンを開始します", 600, 620) and find("よろしいですか", 620, 645):
            if (panel == "free" if named else
                    find("1日全回復無料残り1回", 540, 575) and find("スタミナを全回復させて", 575, 600)):
                return "free", yes
            tickets = [int(m[1]) for r in rows if 540 < r["y"] < 575
                       and (m := re.fullmatch(r"全回復チケット残り([1-9][0-9]*)枚", norm(r["text"])))]
            if len(tickets) == 1 and find("全回復チケット1枚でスタミナを全回復させて", 575, 600):
                state["tickets_before"] = tickets[0]
                return "ticket", yes
            if not inspect_refill and diagnostics is not None and (checks := _refill_checks(rows)):
                diagnostics["refill_checks"] = checks
            raise Halt("unrecognized_refill")
        require(ordinary(rows), "unrecognized_shortage")
        return "shortage", yes
    intro = find(stage["title"], 144, 184) if ranked else find(stage["level"], 125, 230)
    if ranked and intro:
        suffix = norm(prefix).removeprefix(norm(stage["title"]))
        subtitles = [norm(r["text"]) for r in rows if 192 < r["y"] < 218 and 117 < r["x"] < 292]
        require(prefix.startswith(stage["title"]) and suffix
                and any(222 < r["y"] < 250 and norm(r["text"]).startswith(suffix) for r in rows), "stage_changed")
        if sent != ["decline"]:
            require(route == ["tier"] and state.get("level") == stage["level"]
                    and len(subtitles) == 1 and subtitles[0], "stage_changed")
            state["subtitle"] = subtitles[0]
    if not intro:
        require(retreat or matches(frame[266:1048, 266:526], base[266:1048, 266:526], .96), "unrecognized_view")
        if ranked:
            hits = [r for v, r in tier_hits(frame, stages, rows, for_stage=stage["id"]) if v["id"] == stage["id"]
                    and v.get("stars") == stars and v.get("stp") == stage["stp"] and norm(r["text"]) == norm(prefix)]
            require(len(hits) == 1, "ambiguous_tier")
            row = hits[0]
            state["level"] = stage["level"]
        else:
            levels, joined = _named_rows(stages, rows)
            name = norm(stage["level"])
            if name in joined:
                row = joined[name]
                require(row and levels[name][0] == stage, "unrecognized_view")
            else:
                row = find(stage["level"], 245, 1048)
                require(row and any(0 < r["y"] - row["y"] < 70 and f"STP最大{stage['stp']}消費" in norm(r["text"])
                                    for r in rows), "unrecognized_view")
        return "tier", row
    names = ("キャンセル", "デッキ選択", "OK")
    target = names[0] if sent == ["decline"] else names[2]
    hits = [r for r in rows if 560 < r["y"] < 770 and norm(r["text"]) in names]
    original = {norm(r["text"]): r for r in hits}
    missing = [key for key, name in zip(("cancel", "deck", "ok"), names) if name not in original]
    if diagnostics is not None and missing:
        diagnostics.setdefault("intro_missing", []).append(missing)
    require(len(hits) == len(original) >= 2 and target in original
            and ("OK" not in original or original["OK"]["x"] > 300)
            and max(r["y"] for r in hits) - min(r["y"] for r in hits) < 16
            and [norm(r["text"]) for r in sorted(hits, key=lambda r: r["x"])] == [n for n in names if n in original]
            and len({r["x"] for r in hits}) == len(hits), "unrecognized_intro")
    if missing:
        require(all(r["text"] == name for name, r in original.items()), "unrecognized_intro")
        zoom = read(cv.resize(frame[522:782, 24:519], None, fx=2, fy=2, interpolation=cv.INTER_CUBIC))
        buttons = sorted((r for r in zoom if norm(r["text"]) in names), key=lambda r: r["x"])
        require(tuple(r["text"] for r in buttons) == names and buttons[0]["x"] < buttons[1]["x"] < buttons[2]["x"]
                and 24 + buttons[2]["x"] * 495 / 540 > 300
                and (max(r["y"] for r in buttons) - min(r["y"] for r in buttons)) * 260 / 1200 < 10
                and all(abs(24 + r["x"] * 495 / 540 - original[name]["x"]) < 8
                        and abs(522 + r["y"] * 260 / 1200 - original[name]["y"]) < 8
                        for name, r in zip(names, buttons) if name in original), "unrecognized_intro")
    return ("cancel" if sent == ["decline"] else "intro"), original[target]


def _matches_proof(scope, device):
    proof = scope.get("device_proof")
    require(isinstance(proof, dict) and proof.keys() == {"salt", "digest"}
            and isinstance(proof["salt"], str) and re.fullmatch("[0-9a-f]{32}", proof["salt"])
            and isinstance(proof["digest"], str) and re.fullmatch("[0-9a-f]{64}", proof["digest"]),
            "invalid_device_proof")
    return device_digest(proof["salt"], device) == proof["digest"]


class Phone:
    def __init__(self, directory, job, base, scope):
        self.inventory = Inventory(*load_keys(directory / "vmos.env"))
        created = datetime.fromisoformat(job["created"].replace("Z", "+00:00")).timestamp() * 1000
        inventory = self.api("userPadList")
        pads = [p for p in inventory if p.get("countryCode") == "HK"
                and p.get("configName") == "V08" and p.get("androidVersion") == "13"
                and p.get("status") == 1 and p.get("shareStatus") == "not_sharing"
                and p.get("isTrialEquipment") is False and p["createTime"] <= created
                and p["signExpirationTime"] > time.time() * 1000
                and p["signExpirationTime"] - p["createTime"] == 86400000]
        if "device_proof" in scope:
            pads = [p for p in pads if _matches_proof(scope, device_key(p))]
            require(pads, "device_changed")
        require(len(pads) == 1 and sum(p.get("padCode") == pads[0]["padCode"] for p in inventory) == 1,
                "daily_phone_ambiguous")
        self.device = device_key(pads[0])
        self.code = pads[0]["padCode"]
        self.base = base
        info, = self.api("getLongGenerateUrl", padCodes=[self.code], format="jpg",
                         width="540", height="1200", quality=90)
        url = urlsplit(info["url"])
        require(info["success"] and info["padCode"] == self.code and url.scheme == "https"
                and url.hostname.endswith((".armcloud.net", ".vmoscloud.com")), "screen_unavailable")
        self.url = info["url"]

    def api(self, method, **data):
        return self.inventory._request(method, "POST", json.dumps(data, separators=(",", ":")))

    def capture(self):
        try:
            response = httpx.get(self.url, timeout=12, trust_env=False, follow_redirects=False)
        except httpx.ReadTimeout:
            response = httpx.get(self.url, timeout=12, trust_env=False, follow_redirects=False)
        require(response.status_code == 200 and response.content.startswith(b"\xff\xd8\xff"), "screen_unavailable")
        return decode(response.content)

    def frame(self, *, inspect=False):
        until = time.monotonic() + 6
        while True:
            frame = self.capture()
            if matches(frame[43:80, 15:126], self.base[43:80, 15:126], .96):
                return frame
            if inspect and matches(frame[65:80, 34:115], self.base[65:80, 34:115], .97):
                label = cv.matchTemplate(frame[44:65, 47:111], self.base[45:64, 48:110], cv.TM_CCOEFF_NORMED)
                level = read_stats(self.base).get("level")
                if label.max() > .97 and level is not None and level == read_stats(frame).get("level"):
                    return frame
            require(time.monotonic() < until and (frame[66:173, 39:498].min(axis=2) > 220).mean() > .70,
                    "role_changed")
            time.sleep(.7)

    def touch(self, row):
        x, y = (int(row[k] + row[s] / 2) for k, s in (("x", "w"), ("y", "h")))
        result, = self.api("simulateTouch", padCodes=[self.code], width=540, height=1200, pointCount=1,
                           positions=[dict(actionType=a, x=x, y=y, nextPositionWaitTime=68 if a == 0 else 0)
                                      for a in (0, 1)])
        require(result["padCode"] == self.code and result["dispatchCode"] == 200, "dispatch_unconfirmed")
        return result["taskId"]

    def completed(self, task):
        for _ in range(6):
            detail, = self.api("padTaskDetail", taskIds=[task])
            require(detail["padCode"] == self.code and str(detail["taskId"]) == str(task), "task_mismatch")
            if detail["taskStatus"] == 3:
                return True
            require(detail["taskStatus"] in (1, 2, 9), "task_failed")
            time.sleep(.6)
        return False


def marker_evidence(frame):
    detector = Reader()
    hand = detector.read(frame)
    stats = read_stats(frame)
    indicators = SkillReader().battle_indicators(frame)
    return dict(marker=detector.detail.get("marker"), hand_detected=hand is not None,
                header_fields=[key for key in ("level", "bag", "stones", "stp") if key in stats],
                menu_header=menu_header(stats, indicators), **indicators)


def observed_balance(frame, stats=None):
    from portal.vmos_hud import evidence_balance

    if stats is None:
        stats = read_stats(frame)
    if type(stats.get("stones")) is int and (values := evidence_balance(frame, stats)):
        return dict(stp=values[0], maximum=values[1], stones=stats["stones"])


def _refill_center(frame, rows):
    from portal.transfer_screen import completion_panels

    names = {"OK": "ok", "YES": "yes", "NO": "no", "はい": "yes", "いいえ": "no", "キャンセル": "cancel"}
    buttons, body, panel = set(), [], False
    for r in sorted((r for r in rows if 490 < r["y"] < 711), key=lambda r: (r["y"], r["x"])):
        label = _literal(r["text"])
        if label in names:
            buttons.add(names[label])
            box = r["x"] + r["w"]//2, r["y"] + r["h"]//2, r["w"], r["h"]
            panel |= len(completion_panels(frame, box)) == 1
        else:
            body.append(label)
    text = "".join(body)
    if re.search(r"復活|蘇生|コンティニュー|再挑戦", text):
        center = "revival"
    elif re.search(r"購入|有償|決済|課金|支払|[竜龍]石|商品|交換|[¥$円]", text):
        center = "payment"
    elif "スタミナ不足" in text or "スタミナがありません" in text:
        center = "shortage"
    elif re.search(r"スタミナ(?:が|を)(?:全)?回復しました", text):
        center = "refill_done"
    elif "無料" in text:
        center = "free"
    elif match := re.fullmatch(r"(?:確認)?(?:ダンジョンを)?(開始|出発)(?:する|します)(?:か|[。、]?よろしいですか)?[?。]?", text):
        center = "start" if match[1] == "開始" else "departure"
    elif buttons or re.search(r"回復|よろし|同意|承認|確認|ますか|ですか", text):
        center = "prompt"
    else:
        center = "other" if text else "none"
    return dict(center=center, buttons=",".join(sorted(buttons)) or "none", panel=panel)


def _completion_probe(frame, hole, seed, row):
    from drapo.linux_ocr import literal_button
    from drapo.vision_agent import RecoveryDecision
    from portal.targets import infer_button
    from portal.transfer_screen import inside

    x, y, w, h = (row[k] for k in ("x", "y", "w", "h"))
    bottom = seed["y"] + seed["h"]
    if y <= bottom:
        return ("above" if y+h <= seed["y"] else "body"), None
    point = round((x+w/2)/.54), round((y+h/2)/1.2)
    decision = infer_button(RecoveryDecision("tap", None, None, None, points=point), frame)
    if not decision.target_box:
        return "no_box", None
    left, top, right, end = (round(n*s) for n, s in zip(decision.target_box, (.54, 1.2, .54, 1.2)))
    if not (bottom < top <= y < y+h <= end and left <= x < x+w <= right
            and inside(hole, left, top, right-left, end-top)):
        return "crossing", None
    gray = cv.cvtColor(frame, cv.COLOR_BGR2GRAY)
    for contour in cv.findContours(cv.Canny(gray, 60, 150), cv.RETR_LIST, cv.CHAIN_APPROX_SIMPLE)[0]:
        a, b, width, height = cv.boundingRect(contour)
        if (b > bottom and width >= 2*height and height >= 24 and cv.contourArea(contour) >= .9*width*height
                and inside(hole, a, b, width, height) and not (a <= x+w/2 < a+width and b <= y+h/2 < b+height)):
            return "second", None
    try:
        lines = read(cv.resize(frame[top:end, left:right], None, fx=3, fy=3, interpolation=cv.INTER_CUBIC))
    except subprocess.TimeoutExpired:
        return "timeout", None
    if len(lines) != 1 or not literal_button(normalize("NFKC", lines[0]["text"]).strip()):
        return "unclear", None
    return "ok", (row, decision.target_box)


def _completion_control(frame, rows, *, evidence=None, diagnostic=None):
    from portal.transfer_screen import completion_panels, inside, panel_control, red_boxes

    def box(r):
        return r["x"] + r["w"]//2, r["y"] + r["h"]//2, r["w"], r["h"]

    seeds = [r for r in rows if 490 < r["y"] < 711
             and re.fullmatch(r"スタミナ(?:が|を)(?:全)?回復しました[!。]*", _literal(r["text"]))]
    if len(seeds) != 1:
        return dict(done_frame="multiple" if seeds else "phrase")
    seed, = seeds
    panels = completion_panels(frame, box(seed))
    if len(panels) != 1:
        return dict(done_frame="multiple" if panels else "missing")
    _, hole, _ = panels[0]
    bottom = seed["y"] + seed["h"]
    red = [(x, y, w, h) for x, y, w, h in red_boxes(frame) if 60 <= w <= 158 and 30 <= h <= 85
           and y-h//2 > bottom and inside(hole, x-w//2, y-h//2, w, h)]
    result = dict(done_frame="unique", done_red=bool(red))
    controls = {"OK": "ok", "閉じる": "close", "とじる": "close", "クローズ": "close", "CLOSE": "close"}
    others, unknown, context, content = [], [], set(), []
    title = None
    left, top, width, height = cv.boundingRect(hole)
    for r in rows:
        x, y, w, h = (r[k] for k in ("x", "y", "w", "h"))
        if r is seed or x+w <= left or y+h <= top or x >= left+width or y >= top+height:
            continue
        text = _literal(r["text"])
        content.append(text)
        if not inside(hole, x, y, w, h):
            context.add("crossing")
        elif y+h <= seed["y"] and re.fullmatch(r"スタミナ(?:全)?回復(?:完了)?|回復完了|お知らせ", text):
            if "title" in context:
                context.add("choice")
            context.add("title")
            title = r
        elif re.fullmatch(r"(?:STP|スタミナ)?(?:\+[0-9]+|[0-9]+→[0-9]+|[0-9]+回復)[!。]?", text):
            context.add("amount")
        elif re.search(r"購入|支払|有償|[竜龍]石|復活|チケット|再挑戦|交換|[¥$円]", text):
            context.add("risk")
        elif re.search(r"\?|よろし|ですか|ますか|同意|承認|使用|回復する|回復させて|もう一度|残り[0-9]+回", text):
            context.add("choice")
        elif text in controls:
            others.append(r)
        elif re.fullmatch(r"画面を(?:タップ|タッチ)(?:して閉じる|すると閉じます)[!。]?", text):
            context.add("tap_close")
        elif re.search(r"タップ|タッチ|TAP|TOUCH", text, re.I):
            context.add("tap_hint")
        elif panel_control(text) or text in ("キャンセル", "出発する", "戻る"):
            context.add("choice")
        else:
            context.add("unknown")
            unknown.append(r)
    if context:
        result["done_context"] = ",".join(sorted(context))
    if "crossing" in context:
        result["done_probe"] = "crossing"
    elif unknown and evidence is None:
        if len(unknown) != 1 or red or others or context - {"title", "amount", "unknown"}:
            result["done_probe"] = "conflict"
        else:
            result["done_probe"], _ = _completion_probe(frame, hole, seed, unknown[0])
    if context & {"risk", "choice", "crossing"}:
        return dict(result, done_control="conflict")
    if len(red) > 1 or len(others) > 1:
        return dict(result, done_control="multiple")
    if others and others[0]["y"] <= bottom:
        return dict(result, done_control="conflict")
    if red and others:
        x, y, w, h = red[0]
        if abs(box(others[0])[0]-x) > w//2 or abs(box(others[0])[1]-y) > h//2:
            return dict(result, done_control="conflict")
    if evidence is not None:
        evidence.append(((left, top, width, height), _literal(seed["text"]), tuple(content)))
        return result
    if diagnostic is not None:
        hint = unknown[0] if len(unknown) == 1 and unknown[0]["y"] >= bottom else None
        diagnostic.append((hole, {name: box(row) for name, row in (("done", seed), ("title", title), ("hint", hint)) if row}))
    if not red:
        return dict(result, done_control=controls[_literal(others[0]["text"])] if others else
                    "unclear" if "unknown" in context else "none")
    x, y, w, h = red[0]
    button = frame[y-h//2:y-h//2+h, x-w//2:x-w//2+w]
    try:
        detected = read(cv.resize(button, None, fx=3, fy=3, interpolation=cv.INTER_CUBIC))
    except subprocess.TimeoutExpired:
        detected = []
    label = _literal(detected[0]["text"]) if len(detected) == 1 else ""
    if others and label and label != _literal(others[0]["text"]):
        return dict(result, done_control="conflict")
    return dict(result, done_control=controls.get(label, "unclear"))


def _refill_view(frame, stage, stages, state, *, evidence=None, diagnostic=None):
    from portal.menus import SESSION_CONFLICT, UNSAFE, protected_game

    rows = read(frame)
    details = _refill_center(frame, rows) if evidence is None else {}
    labels = [_literal(r["text"]) for r in rows]
    text = "".join(labels)
    if (protected_game(rows) or SESSION_CONFLICT.search(text) or UNSAFE.search(text)
            or evidence is not None and any(t in labels for t in ("YES", "NO", "はい", "いいえ", "キャンセル", "スタミナ不足"))
            or re.search(r"復活|再挑戦|蘇生|有償|[竜龍]石|商品|交換|[¥$円]", text)):
        return "risk", False, "none", details
    header = True
    try:
        _check_named_header(frame, rows, stage, stages, state.copy(), None, "live")
    except Halt:
        header = False
    if header and (evidence is not None or details["center"] == "refill_done"):
        details.update(_completion_control(frame, rows, evidence=evidence, diagnostic=diagnostic))
    if evidence is not None:
        return
    band = state["header_band"]
    if band == "departure":
        label, box = "出発する", (41, 1093, 282, 1135)
    else:
        label, box = "部屋作成", (222, 615, 324, 659)
    left, top, right, bottom = box
    controls = [t for t, r in zip(labels, rows) if left <= r["x"] + r["w"]/2 < right
                and top <= r["y"] + r["h"]/2 < bottom]
    control = band if controls == [label] and (band == "preview" or "メンバー募集中" in text) else "none"
    details["stage_control"] = control if header else "none"
    if any(t in labels for t in ("YES", "NO", "はい", "いいえ", "スタミナ不足")):
        return "dialog", header, "prompt", details
    if "OK" in labels:
        done = labels.count("OK") == 1 and re.search(r"スタミナ(?:が|を)(?:全)?回復しました", text)
        return "refill_ok" if done else "dialog", header, "ok", details
    if re.search(r"回復|よろし|同意|承認|確認|ますか|ですか", text):
        return "dialog", header, "prompt", details
    return ("header_unavailable" if not header else "other" if control == "none" else band), header, control, details


def _red_region(frame, control, bands, panel):
    from portal.transfer_screen import _control_edges

    left, top, right, bottom = _control_edges(control)
    hits = []
    for name, box in bands.items():
        l, t, r, b = _control_edges(box)
        if l < right and r > left and t < bottom and b > top:
            hits.append(name)
    if "title" not in bands:
        header = "missing"
    elif len(hits) > 1:
        header = "mixed"
    elif not (left <= bands["title"][0] < right and top <= bands["title"][1] < bottom):
        header = "off_center"
    elif bottom > _control_edges(bands["done"])[1]:
        header = "body"
    elif 2*(bottom-panel[1]) > panel[3]:
        header = "below_midline"
    else:
        header = "matched"
    mask = cv.inRange(frame[top:bottom, left:right], (0, 0, 116), (95, 100, 255))
    _, _, w, h = control
    parts = cv.connectedComponentsWithStats(mask)[2][1:]
    large = sum(rw >= .75*w and rh >= .75*h and abs(x+rw//2-w//2) <= w//8 for x, _, rw, rh, _ in parts)
    return dict(red_header=header, red_overlap="mixed" if len(hits) > 1 else hits[0] if hits else "other",
                red_fill="solid" if large == 1 else "scattered" if len(parts) and not large else "unknown")


def _worker_panel(first, second, diagnostic):
    from portal.transfer_screen import check_refill_panel, inside, red_boxes

    result = dict(worker_panel="unavailable", worker_red="unknown", red_header="unknown")
    try:
        anchor, reason = check_refill_panel(first)
        current, error = check_refill_panel(second, anchor)
        if not anchor or not current:
            changed = reason != error
            result.update(worker_panel="changed" if changed else "rejected", worker_red="changed" if changed else "unknown")
            if (reason == error == "controls" and len(diagnostic) == 2
                    and all(abs(a-b) <= 2 for a, b in zip(*(cv.boundingRect(row[0]) for row in diagnostic)))
                    and all(inside(hole, 270, 600, 1, 1) and sum(
                        w >= 45 and h >= 20 and inside(hole, x-w//2, y-h//2, w, h)
                        for x, y, w, h in red_boxes(im)) > 1 for im, (hole, _) in zip((first, second), diagnostic))):
                result["worker_red"] = "multiple"
            result["red_header"] = result["worker_red"]
            return result
        result["worker_panel"] = "ready"
        if len(diagnostic) != 2 or not all(np.array_equal(panel[1], row[0])
                                           for panel, row in zip((anchor, current), diagnostic)):
            return result
        if not anchor[2]:
            return dict(result, worker_red="none", red_header="none")
        a, b = [_red_region(im, panel[2][0], row[1], panel[0])
                for im, panel, row in zip((first, second), (anchor, current), diagnostic)]
        if a == b:
            return dict(result, worker_red="one", **a)
        return dict(result, worker_red="changed", red_header=a["red_header"] if a["red_header"] == b["red_header"] else "changed")
    except Exception:
        return result


def _overflow_receipt(call, directory, job, reference):
    prior = job["job_id"]
    path = directory / f"stp-{prior}.json"
    if path.exists():
        state = json.loads(path.read_text())
        require(reference is None and state["named_shortage"] == prior and not state.get("attaching")
                and not state.get("job_id"), "stp_unclear")
        return state
    recent = call("get_test_diagnostics").get("recent", [])
    require(recent and recent[0]["job_id"] == prior, "job_changed")
    for run in recent[1:10]:
        require(run["id"] == job["id"] and run["action"] == "run" and run["count"] == 1 and run.get("active") is False
                and run["phase"] == "off" and run["result"] == "incomplete", "stp_unclear")
        source = run["job_id"]
        path = directory / f"stp-{UUID(source)}.json"
        if not path.exists():
            continue
        require(not path.is_symlink() and path.stat().st_size <= 4096, "stp_unclear")
        state = json.loads(path.read_text())
        require(valid_pre_departure(state, source) and state["job_id"] == prior and state["stage"] == job["id"]
                and reference in (None, state["pre_departure"]), "stp_unclear")
        _unspent_worker(call, state, prior)
        return state
    raise Halt("stp_unclear")


def _live_overflow(call, directory, scope, job, phone, frame, current, reference):
    try:
        state = _overflow_receipt(call, directory, job, reference)
        before = state["before"]
        stage, = [s for s in scope["stages"] if s["id"] == job["id"] and not s.get("expired") and not s.get("unlock")]
        require(job["action"] == "run" and job["count"] == 1 and job["result"] == "incomplete"
                and state["sent"] == ["shortage", "free"] and not state.get("task") and not state.get("uncertain")
                and state["stage"] == stage["id"] and state["level"] == stage["level"]
                and state["header_band"] in ("preview", "departure") and scope.get("all_stages")
                and sum(norm(_literal(s.get("level") or "")) == norm(_literal(stage["level"])) for s in scope["stages"]) == 1
                and state["device"] == phone.device and _matches_proof(scope, phone.device)
                and 0 < before["stp"] < state["cost"] == stage["stp"] <= before["maximum"]
                and current == dict(before, stp=before["stp"] + before["maximum"])
                and matches(frame[43:80, 15:126], phone.base[43:80, 15:126], .96), "stp_unclear")
    except (OSError, ValueError, KeyError, TypeError):
        raise Halt("stp_unclear") from None
    time.sleep(.65)
    second = phone.frame()
    require(balance(second) == current, "stp_unclear")
    latest = call("get_test_scope")
    require(latest.get("original_device_available") and _matches_proof(latest, phone.device), "device_changed")
    diagnostic = []
    try:
        first, last = [_refill_view(im, stage, scope["stages"], state, diagnostic=diagnostic) for im in (frame, second)]
    except subprocess.TimeoutExpired:
        return dict(observed="other", **_worker_panel(frame, second, []))
    if first[:3] != last[:3]:
        return dict(observed="changed", **_worker_panel(frame, second, []))
    stable = {key: value for key, value in first[3].items() if last[3].get(key) == value}
    return dict(observed=first[0], header_match=first[1], control=first[2], **_worker_panel(frame, second, diagnostic), **stable)


def _result_markers(frame, rows, markers):
    from portal.transfer_screen import rectangles
    from portal.vmos_hud import battle_hud
    from portal.vmos_panels import BOXES, crop, feature, patterns, same

    labels = [(_literal(r["text"]), r) for r in rows if _literal(r["text"])]
    require(labels, "unreadable")
    boxes = BOXES["results"]
    first, central, third = (same(feature(crop(frame, box)), ref) for box, ref in zip(boxes, patterns()["results"]))
    left, top, width, height = boxes[1]

    def side(row):
        x, y = row["x"] + row["w"]/2, row["y"] + row["h"]/2
        if not top <= y < top + height:
            return "unknown"
        if left <= x < left + width:
            return "central"
        return "left" if x < left else "right"

    text = "".join(t for t, _ in labels)
    levelup = any(norm(t) == "レベルアップまで" for t, _ in labels)
    items = any(t in ("入手カード", "入手アイテム", "獲得アイテム", "獲得カード") for t, _ in labels)
    targets = [side(r) for t, r in labels if t == "次へ"]
    position = targets[0] if len(targets) == 1 else "multiple" if targets else "none"
    retry_rows = [(t, r) for t, r in labels if re.search(r"再挑戦|再戦|リトライ|もう一度|もう一回|retry", t, re.I)]
    retries = [side(r) for t, r in retry_rows]
    across = any(r["x"] < 270 < r["x"] + r["w"] for t, r in retry_rows)
    merged = any("次へ" in t for t, r in retry_rows)
    row_kind = "joint" if merged else "spanning" if across else "separate" if retry_rows else "none"
    return dict(result_anchor=("none", "first", "third", "both")[int(first) + 2*int(third)],
                result_central=bool(central), result_page=("unknown", "levelup", "items", "both")[int(levelup) + 2*int(items)],
                result_next=position, result_retry=bool(retries),
                result_retry_row=row_kind, result_fields=bool(rectangles(frame)),
                result_marker_high=bool((markers.get("marker") or 0) >= .58),
                result_opposite_retry={"left": "right", "right": "left"}.get(position) in retries,
                result_revive=bool(re.search(r"復活|蘇生|コンティニュー", text)),
                result_payment=bool(re.search(r"購入|課金|支払|決済|有償|[竜龍]石|[¥$円]", text)),
                result_confirm=bool(re.search(r"確認|よろし|ますか|ですか|承認|同意|[?]", text))
                    or any(t in ("YES", "NO", "OK", "はい", "いいえ", "キャンセル") for t, _ in labels),
                result_depart=bool(re.search(r"出発|部屋作成|冒険開始", text)),
                result_battle=bool(markers["hand_detected"] or battle_hud(markers)))


def _result_guard(frame):
    try:
        from portal.menus import result_content_risk

        view = frame.copy()
        view[:96] = view[1176:] = 0
        rows = text_lines(cv.imencode(".png", view)[1].tobytes(), reader=READER, timeout=1.5)
        if any(c.isalnum() for row in rows for c in _literal(row["text"])):
            risk = result_content_risk(rows)
            if risk is None:
                return "none"
            if type(risk) is str and risk in (
                    "credentials", "conflict", "charge", "account", "symbol", "symbol_joined", "unsafe_text"):
                return risk
    except Exception:
        pass
    return "unavailable"


def _result_pair(phone, frame, lines, markers):
    try:
        first = _result_markers(frame, lines, markers)
        time.sleep(.35)
        second = phone.frame(inspect=True)
        last = _result_markers(second, read(second), marker_evidence(second))
        if first == last:
            guard = _result_guard(frame)
            return dict(result_pair="stable", result_guard=guard if guard == _result_guard(second) else "unavailable",
                        **first)
        return dict(result_pair="changed")
    except Halt as exc:
        return dict(result_pair="changed" if str(exc) == "role_changed" else "unknown")
    except Exception:
        return dict(result_pair="unknown")


def _return_references(call, sync):
    def key(value):
        try:
            require(str(UUID(value)) == value, "job_changed")
        except (ValueError, TypeError, AttributeError):
            raise Halt("job_changed") from None
        return value

    source = key(sync["resultFrom"])
    chain = []
    seen = {source}
    row = sync
    while True:
        current = key(row.get("job_id"))
        require(current not in seen and row.get("resultFrom") == source and row.get("action") == "sync"
                and row.get("active") is False and row.get("phase") == "off"
                and row.get("result") in ("success", "incomplete"), "job_changed")
        seen.add(current)
        chain.append(row)
        if "returnAfter" not in row:
            break
        previous = key(row["returnAfter"])
        require(previous not in seen, "job_changed")
        row = call("get_job_log", job_id=previous)
        require(row.get("job_id") == previous and row.get("result") == "incomplete"
                and row.get("returnClaim") == "unclaimed", "job_changed")
    job = call("get_job_log", job_id=source, inspect_frames=True, metadata_only=True)
    require(job.get("job_id") == source and job.get("action") == "run" and job.get("active") is False
            and job.get("result") == "incomplete" and job.get("phase") == "off"
            and job.get("worker_control") == "vmos_session_v1", "job_changed")
    return [*chain, job]


def _check_return_chain(call, chain):
    recent = call("get_test_diagnostics").get("recent", [])
    require(len(recent) >= len(chain) and all(row.get("active") is False and expected.get("updated")
            and all(row.get(k) == expected[k] for k in ("job_id", "action", "result", "phase", "updated"))
            for row, expected in zip(recent, chain)), "job_changed")


def live_view(call, directory, scope, latest):
    context = {}
    try:
        require(scope.get("sync_role") and scope.get("original_device_available"), "original_device_unavailable")
        require(latest and latest.get("active") is False and latest.get("job_id"), "no_idle_job")
        job = call("get_job_log", job_id=latest["job_id"])
        require(job.get("active") is False and job.get("job_id") == latest["job_id"], "job_changed")
        sync = job if "resultFrom" in job else None
        if sync:
            require(all(latest.get(k) == sync.get(k) for k in ("action", "phase", "result")), "job_changed")
            require(scope.get("device_proof"), "invalid_device_proof")
            chain = _return_references(call, sync)
            _check_return_chain(call, chain)
            job = chain[-1]
        refs = [r for r in job["incidents"] if r.get("has_image") and
                r["phase"] in ("event_run", "menu", "events", "results", "loss_return")][:3]
        require(refs, "no_menu_reference")

        def references():
            yield from refs
            inspected = job if sync else call("get_job_log", job_id=job["job_id"], inspect_frames=True)
            require(inspected.get("active") is False and inspected.get("job_id") == job["job_id"], "job_changed")
            for row in inspected["incidents"]:
                if row.get("has_image") and row["phase"] == "selection":
                    yield row
                    break

        candidates = []
        overflow_reference = None
        for ref in references():
            ref_id = ref["incident_id"]
            context.update(ref_id=ref_id, error_stage="reference")
            base = decode(call("get_job_screenshot", job_id=job["job_id"], incident_id=ref_id)["jpeg"])
            stats = read_stats(base)
            if type(stats.get("stones")) is not int:
                continue
            if values := observed_balance(base, stats):
                maximum = values["maximum"]
                break
            candidates.append((ref, base))
        else:
            require(candidates, "stones_unclear")
            timeout_ref = None
            for ref, base in candidates:
                ref_id = context["ref_id"] = ref["incident_id"]
                try:
                    reading = balance(base)
                    maximum = reading["maximum"]
                    require(0 <= reading["stp"] <= 9999 and 10 <= maximum <= 9999, "stp_unclear")
                    if reading["stp"] > maximum:
                        overflow_reference = reading
                    break
                except subprocess.TimeoutExpired:
                    timeout_ref = ref_id
                except Halt as exc:
                    if str(exc) not in ("stp_unclear", "stones_unclear"):
                        raise
            else:
                if timeout_ref is not None:
                    context["ref_id"] = timeout_ref
                    raise Halt("reference_ocr_timeout")
                raise Halt("stp_unclear")
        try:
            times = [datetime.fromisoformat(value.replace("Z", "+00:00"))
                     for value in (job["created"], ref["created"], job["updated"])]
            if sync:
                times.extend(datetime.fromisoformat(row[key].replace("Z", "+00:00"))
                             for row in reversed(chain[:-1]) for key in ("created", "updated"))
        except (KeyError, AttributeError, TypeError, ValueError):
            raise Halt("invalid_reference_time") from None
        require(all(t.tzinfo for t in times) and times == sorted(times), "invalid_reference_time")
        context["error_stage"] = "live"
        phone = Phone(directory, ref, base, scope)
        if sync:
            require(_matches_proof(scope, phone.device), "device_changed")
        frame = phone.frame(inspect=True)
        observed = datetime.now(timezone.utc)
        current = observed_balance(frame) or balance(frame)
        require(0 <= current["stp"] <= 9999 and 10 <= current["maximum"] <= 9999, "stp_unclear")
        require(current["maximum"] == maximum, "role_changed")
        require(overflow_reference is None or overflow_reference == current, "stp_unclear")
        if current["stp"] > maximum:
            require(not sync, "stp_unclear")
            details = _live_overflow(call, directory, scope, job, phone, frame, current, overflow_reference)
            check(call, job["job_id"], job["id"])
            require((datetime.now(timezone.utc) - observed).total_seconds() < 12, "stale_frame")
            return dict(observed_at=observed.isoformat(timespec="seconds"), ref_id=ref_id,
                        view=details["observed"], tiers=[], **current, **details)
        lines = read(frame)
        labels = {norm(r["text"]) for r in lines}
        home = all(any(900 < r["y"] < 992 and r["x"] // 180 == column and name in norm(r["text"])
                       for r in lines) for column, name in enumerate(("ダンジョン", "スペシ", "バトル")))
        view = next((v for k, v in (("スタミナ不足", "shortage"), ("コンティニューしますか", "revive"),
                    ("レベルアップまで", "results"), ("みんなと冒険開始", "lobby"), ("デッキ選択", "intro"),
                    ("アイテム所持一覧", "inventory"), ("最新のデータをダウンロードします", "data_update"))
                    if k in labels), "home" if home else "unknown")
        tiers = visible_tiers(frame, scope["stages"], lines) if scope.get("all_stages") and view == "unknown" else []
        if tiers:
            view = "tiers"
        markers = marker_evidence(frame)
        details = _result_pair(phone, frame, lines, markers) if view == "results" else {}
        if sync:
            current_scope = call("get_test_scope")
            require(current_scope.get("sync_role") and current_scope.get("original_device_available")
                    and _matches_proof(current_scope, phone.device), "device_changed")
            require(call("get_job_log", job_id=sync["job_id"]) == sync, "job_changed")
            _check_return_chain(call, chain)
        else:
            recent = call("get_test_diagnostics").get("recent", [])
            require(recent and recent[0].get("job_id") == job["job_id"] and recent[0].get("active") is False,
                    "job_changed")
        require((datetime.now(timezone.utc) - observed).total_seconds() < 12, "stale_frame")
        return dict(observed_at=observed.isoformat(timespec="seconds"), ref_id=ref_id, view=view, **current, tiers=tiers,
                    live_jpeg=markers, **details)
    except Halt as exc:
        return {"error": str(exc), **context}


def check(call, job_id, stage_id):
    status = call("get_test_diagnostics")
    require(status.get("blockers") == [] and status.get("recent"), "not_available")
    job = status["recent"][0]
    require(job["job_id"] == job_id and job["id"] == stage_id and job["active"] is False and not job.get("outcome_unknown")
            and job["phase"] == "off" and job["result"] == "incomplete" and job["victories"] == 0, "job_changed")


def _full_refill(state):
    before = state["before"]
    return dict(before, stp=before["stp"] + before["maximum"])


def valid_pre_departure(state, source):
    before = state.get("before")
    full = state.get("pre_departure")
    return (state.get("refill_done_from") == state.get("named_shortage") == source
            and state.get("sent") == ["shortage", "free"] and state.get("attaching") is True
            and state.get("header_band") in ("preview", "departure")
            and all(type(state.get(k)) is str and state[k] for k in ("nonce", "device", "stage", "level"))
            and not any(state.get(k) for k in ("task", "uncertain", "seek_shortage"))
            and type(before) is dict and type(full) is dict and type(state.get("cost")) is int
            and all(set(row) == {"stp", "maximum", "stones"} and all(type(n) is int for n in row.values())
                    for row in (before, full))
            and 0 <= before["stp"] < state["cost"] <= before["maximum"] and before["stones"] >= 0
            and 10 <= before["maximum"] <= 9999 and full == _full_refill(state))


def attach(call, result, state, path):
    options = {"seek_shortage": True} if state.get("seek_shortage") else {}
    if state.get("refill_done_from"):
        require(not options and state["refill_done_from"] == state.get("named_shortage") == result["source_job"]
                and state.get("attaching") and state["sent"] == ["shortage", "free"]
                and not state.get("task") and not state.get("uncertain")
                and state.get("pre_departure") == _full_refill(state),
                "resume_unconfirmed")
        options["refill_done_from"] = state["refill_done_from"]
    nonce = state["nonce"]
    prior = state.get("resume_pending")
    if prior:
        require(prior == state["job_id"] != result["source_job"] and valid_pre_departure(state, result["source_job"]),
                "resume_unconfirmed")
        options["refill_done_from"] = prior
        nonce = str(uuid5(UUID(state.get("worker_nonce", nonce)), "stp"))
    resumed = call("start_test_run", stage_id=state["stage"], nonce=nonce, rounds=1, **options)
    require(resumed.get("job_id") and resumed.get("id") == state["stage"]
            and resumed["job_id"] not in (result["source_job"], prior)
            and result.get("candidate", resumed["job_id"]) == resumed["job_id"], "resume_unconfirmed")
    if prior:
        record = {k: state.pop(k) for k in ("after", "after_source", "observed_at", "entry", "charge") if k in state}
        state.setdefault("handoffs", {})[prior] = dict(record, job_id=resumed["job_id"])
        state.pop("resume_pending")
        state["worker_nonce"] = nonce
        result.pop("after", None)
    state["job_id"] = result["job_id"] = resumed["job_id"]
    result["status"] = "worker_attached" if state.get("refill_done_from") else "battle_attached"
    result.pop("current", None)
    save(path, state)
    return result


def refilled(state, after):
    before = state["before"]
    return (state["sent"][-1] in ("free", "ticket", "stone") and after["maximum"] == before["maximum"]
            and after["stp"] >= before["maximum"] - state["cost"] and after["stp"] > before["stp"] + 1)


def handoff(phone, call, stage, result, state, path):
    reader, skills = Reader(), SkillReader()
    frames = []
    for i in range(14):
        if i == 12:
            observed = time.monotonic()
        frame = phone.capture()
        hud = skills.battle_indicators(frame)
        if reader.read(frame) or (hud.get("sp_label", 0) >= .90 and hud.get("cpu_seats", 0) >= 2):
            guarded = state.get("seek_shortage") or state.get("named_shortage")
            require(not guarded or state["sent"][-1] != "shortage", "verify_departure")
            check(call, result["source_job"], stage["id"])
            if guarded:
                scope = call("get_test_scope")
                require(scope.get("original_device_available") is True and _matches_proof(scope, state["device"]),
                        "device_changed")
            state["attaching"] = True
            save(path, state)
            return attach(call, result, state, path)
        if matches(frame[43:80, 15:126], phone.base[43:80, 15:126], .96):
            result["current"] = balance(frame)
            if (state["sent"][-1] == "shortage" and not state.get("attaching")
                    and result["current"]["stp"] < stage["stp"]):
                return None
            if refilled(state, result["current"]):
                result["refill_observed"] = True
                if (i >= 12 and state.get("named_shortage") == result["source_job"]
                        and state["sent"] == ["shortage", "free"] and not state.get("seek_shortage")
                        and result["current"] == _full_refill(state)):
                    frames.append(frame)
        if i < 13:
            time.sleep(.65)
    require(len(frames) == 2 and state.get("device") == phone.device and state.get("stage") == stage["id"]
            and state.get("level") == stage["level"] and state.get("header_band") in ("preview", "departure")
            and 0 <= state["before"]["stp"] < state["cost"] == stage["stp"] <= state["before"]["maximum"]
            and (not state.get("attaching") or state.get("refill_done_from") == result["source_job"])
            and not any(state.get(k) for k in ("task", "uncertain", "job_id", "after")), "verify_departure")
    _confirm_completion(call, phone, frames, stage, state, result["source_job"], observed)
    state.update(refill_done_from=result["source_job"], attaching=True, pre_departure=result["current"])
    save(path, state)
    return attach(call, result, state, path)


def _confirm_completion(call, phone, frames, stage, state, latest, observed):
    scope = call("get_test_scope")
    require(scope.get("all_stages") and scope.get("sync_role") and scope.get("original_device_available")
            and _matches_proof(scope, phone.device), "device_changed")
    levels = [s for s in scope["stages"] if norm(_literal(s.get("level") or "")) == norm(_literal(stage["level"]))]
    require(levels == [stage], "stage_changed")
    evidence = []
    for frame in frames:
        _refill_view(frame, stage, scope["stages"], state, evidence=evidence)
    require(len(evidence) == 2 and evidence[0] == evidence[1], "verify_departure")
    x, y, w, h = evidence[0][0]
    require(matches(frames[0][y:y+h, x:x+w], frames[1][y:y+h, x:x+w], .98), "screen_changed")
    check(call, latest, stage["id"])
    require(time.monotonic() - observed < 12, "stale_frame")


def _unspent_stop(failed):
    stop = failed.get("refill_stop")
    usage = failed.get("usage_total", {})
    if stop in REFILL_PRECHECKS:
        return not usage.get("calls") and not usage.get("micro_usd")
    if type(stop) is not str or stop not in REFILL_DISMISSALS or failed.get("moreIncidents") is not False:
        return False
    rows = failed.get("incidents")
    if not (type(rows) is list and len(rows) == 2 and all(len(row.get("decisions", [])) == 1 for row in rows)):
        return False
    menu, event = rows
    local, proposal = (row["decisions"][0] for row in rows)
    return (menu.get("phase") == "menu" and menu.get("attempts") == 0 and local.get("called") is False
            and [local.get(k) for k in ("model", "action", "outcome", "reason")] == ["local", "stop", "failed", "menu_unverified"]
            and event.get("phase") == "event_run" and event.get("attempts") == 1 and proposal.get("called") is True
            and proposal.get("action") == "tap" and proposal.get("outcome") == "proposed"
            and proposal.get("reason") == "" and proposal.get("model") not in (None, "", "local")
            and all(type(usage.get(k)) is int and usage[k] == 1 for k in ("calls", "navigation", "images_sent"))
            and type(usage.get("micro_usd")) is int and usage["micro_usd"] > 0 and not usage.get("unpriced"))


def _unspent_worker(call, state, prior):
    source, stage_id = state["named_shortage"], state["stage"]
    require(prior == state["job_id"] != source and state.get("after", state["pre_departure"]) == state["pre_departure"]
            and state.get("entry", "unknown") == state.get("charge", "unknown") == "unknown"
            and state.get("resume_pending", prior) == prior and prior not in state.get("handoffs", {}), "resume_unconfirmed")
    failed = call("get_job_log", job_id=prior, inspect_frames=True, metadata_only=True)
    require(failed.get("job_id") == prior and failed.get("id") == stage_id and failed.get("action") == "run"
            and failed.get("active") is False and failed.get("phase") == "off" and failed.get("result") == "incomplete"
            and type(failed.get("count")) is int and failed["count"] == 1 and not failed.get("outcome_unknown")
            and not failed.get("evidence_incomplete") and "operatorReceipt" not in failed
            and failed.get("worker_control") == "vmos_session_v1" and re.fullmatch("[0-9a-f]{64}", failed.get("worker_version") or "")
            and all(type(failed.get(k)) is int and failed[k] == 0 for k in ("sent", "done", "verified", "victories", "recovery_inputs"))
            and _unspent_stop(failed), "resume_unconfirmed")


def _resume_worker(call, result, state, path, prior):
    source, stage_id = result["source_job"], state["stage"]
    _unspent_worker(call, state, prior)
    status = call("get_test_diagnostics")
    recent = status.get("recent", [])
    require(recent, "not_available")
    if recent[0].get("job_id") != prior:
        candidate = recent[0]
        require(state.get("resume_pending") == prior and len(recent) > 1 and recent[1].get("job_id") == prior
                and candidate.get("id") == stage_id and candidate.get("action") == "run" and candidate.get("count") == 1,
                "job_changed")
        result["candidate"] = candidate["job_id"]
        return attach(call, result, state, path)
    require(status.get("blockers") == [], "not_available")
    original = call("get_job_log", job_id=source)
    require(original.get("job_id") == source and original.get("id") == stage_id and original.get("action") == "run"
            and original.get("active") is False and original.get("result") == "incomplete" and original.get("count") == 1,
            "job_changed")
    scope = call("get_test_scope")
    require(scope.get("original_device_available") and scope.get("all_stages") and scope.get("sync_role")
            and _matches_proof(scope, state["device"]), "device_changed")
    stages = [s for s in scope["stages"] if s["id"] == stage_id and not s.get("expired") and not s.get("unlock")]
    require(len(stages) == 1 and stages[0]["level"] == state["level"] and stages[0]["stp"] == state["cost"], "stage_changed")
    phone = Phone(path.parent, original, menu_frame(call, original), scope)
    require(phone.device == state["device"], "device_changed")
    observed = time.monotonic()
    first = phone.frame()
    time.sleep(.65)
    frames = (first, phone.frame())
    require(all(balance(f) == state["pre_departure"] for f in frames), "verify_departure")
    _confirm_completion(call, phone, frames, stages[0], state, prior, observed)
    state["resume_pending"] = prior
    save(path, state)
    return attach(call, result, state, path)


def is_loss_menu(job):
    return not job.get("outcome_unknown") and is_return_menu(job)


def is_return_menu(job):
    if (job.get("action") != "run" or job.get("active") is not False or job.get("phase") != "off"
            or job.get("result") != "success" or job.get("moreIncidents") is not False
            or any(type(job.get(k)) is not int or job[k] != n for k, n in (("count", 1), ("done", 1), ("victories", 0)))):
        return False
    try:
        last = job["incidents"][0]
        if last["phase"] != "loss_return" or last["has_image"] is not True:
            return False
        finish, = last["decisions"]
        start, at, end = (datetime.fromisoformat(t.replace("Z", "+00:00"))
                          for t in (job["created"], last["created"], job["updated"]))
        return (at.tzinfo is not None and start <= at <= end
                and finish["action"] == "finish" and finish["outcome"] == "proposed"
                and (finish["called"] is True and finish["model"] == "google/gemini-4-neon"
                     or finish["called"] is False and finish["model"] == "local" and finish["reason"] == "memory_hit"))
    except (KeyError, IndexError, ValueError, TypeError, AttributeError):
        return False


def menu_frame(call, job, *, resumed=False):
    last = job["incidents"][0]
    victory = last["phase"] == "results" and job.get("victories") == 1 and job.get("result") == "success"
    require((last["phase"] == "menu" or victory or resumed and is_return_menu(job)) and last["has_image"], "no_menu_reference")
    ref = call("get_job_screenshot", job_id=job["job_id"], incident_id=last["incident_id"])
    return decode(ref["jpeg"])


def _live_after(call, directory, state, original, run, before, menu):
    def verify():
        scope = call("get_test_scope")
        require(scope.get("all_stages") and scope.get("sync_role") and scope.get("original_device_available"),
                "original_device_unavailable")
        status = call("get_test_diagnostics")
        recent = status.get("recent", [])
        require(status.get("blockers") == [] and recent and recent[0].get("job_id") == state["job_id"]
                and recent[0].get("active") is False and recent[0].get("phase") == "off", "job_changed")
        return scope

    require(run["result"] == "success" and run["done"] == 1 and run["phase"] == "off"
            and not state.get("uncertain") and not state.get("task") and state.get("device"), "resume_unconfirmed")
    start, end, resumed, captured, closed = [datetime.fromisoformat(t.replace("Z", "+00:00")) for t in
        (original["created"], original["updated"], run["created"], run["incidents"][0]["created"], run["updated"])]
    require(start <= end <= resumed <= captured <= closed <= datetime.now(timezone.utc), "invalid_reference_time")
    stones = read_stats(menu).get("stones")
    require(stones == state["before"]["stones"] - int(state["sent"][-1] == "stone"), "check_balance")
    scope = verify()
    phone = Phone(directory, original, before, scope)
    require(phone.device == state["device"], "device_changed")
    first = phone.frame(inspect=True)
    captured_at = time.monotonic()
    time.sleep(.65)
    second = phone.frame(inspect=True)
    require(0 <= time.monotonic() - captured_at < 12, "stale_frame")
    observed = datetime.now(timezone.utc)
    for frame in (first, second):
        require(matches(frame[43:80, 15:126], menu[43:80, 15:126], .96), "role_changed")
        require(matches(frame[300:1070], menu[300:1070], .96), "screen_changed")
    after = balance(second)
    require(balance(first) == after and after["stones"] == stones, "check_balance")
    latest = verify()
    if "device_proof" in scope or "device_proof" in latest:
        require(_matches_proof(latest, phone.device), "device_changed")
    require(after["stp"] - state["before"]["stp"] > ceil((observed - start).total_seconds() / 60),
            "natural_recovery_possible")
    return after, observed.isoformat()


def _return_time(original, run):
    try:
        last = run["incidents"][0]
        plays = run["plays"]
        if not (all(type(job[k]) is int for job in (original, run) for k in ("count", "sent", "done", "verified", "victories"))
                and all(type(job["usage_total"]["battle_ms"]) is int and not job.get("evidence_incomplete")
                        for job in (original, run))
                and original["action"] == run["action"] == "run" and original["result"] == "incomplete"
                and original["phase"] == run["phase"] == "off" and run["result"] == "success"
                and not original.get("outcome_unknown") and run["active"] is False
                and all(original[k] == 0 for k in ("sent", "done", "verified", "victories"))
                and original["usage_total"]["battle_ms"] == 0 and run["usage_total"]["battle_ms"] > 0
                and run["done"] == 1 and last["has_image"] is True and type(plays) is list
                and run["plays_truncated"] is False and len(plays) == run["sent"]
                and all(p["round"] == 1 and p["seq"] == i for i, p in enumerate(plays, 1))
                and sum(p["outcome"] == "seen_on_field" for p in plays) == run["verified"] > 0
                and (last["phase"] == "results" and run["victories"] == 1 or is_return_menu(run))):
            return
        prior, start, frame, end = [datetime.fromisoformat(t.replace("Z", "+00:00")) for t in
                                    (original["updated"], run["created"], last["created"], run["updated"])]
        if prior <= start < frame <= end <= datetime.now(timezone.utc):
            return start, frame, end
    except (IndexError, KeyError, TypeError, AttributeError, ValueError):
        return


def _charge(state, times):
    if not times:
        return "unknown"
    start, frame, end = times
    try:
        at = datetime.fromisoformat(state["observed_at"].replace("Z", "+00:00"))
        source = state["after_source"]
        if not (source == "retained_menu" and at == frame or
                source == "live_original" and end <= at <= datetime.now(timezone.utc)):
            return "unknown"
    except (KeyError, ValueError, AttributeError, TypeError):
        return "unknown"
    allowance = ceil((at-start).total_seconds()/60)
    if allowance >= state["cost"]:
        return "unknown"
    debit = state["pre_departure"]["stp"] - state["after"]["stp"]
    if debit == 0:
        return "no_debit_observed"
    return "compatible" if state["cost"]-allowance <= debit <= state["cost"] else "unknown"


def outcome(call, result, state, path):
    tracked = "pre_departure" in state or "refill_done_from" in state
    if tracked:
        require(valid_pre_departure(state, result["source_job"]), "resume_unconfirmed")
        result.update(refill_observed=True, pre_departure=state["pre_departure"], entry="unknown", charge="unknown")
    options = dict(inspect_frames=True, metadata_only=True) if tracked else {}
    run = call("get_job_log", job_id=state["job_id"], **options)
    require(run.get("job_id") == state["job_id"], "resume_unconfirmed")
    result.update({k: run[k] for k in ("active", "result", "victories", "outcome_unknown", "id") if k in run})
    if run["active"]:
        return dict(result, status="worker_attached" if state.get("refill_done_from") else "battle_attached")
    if "cost" not in state:
        costs = [s["stp"] for s in call("get_test_scope").get("stages", []) if s["id"] == run["id"]]
        require(len(costs) == 1, "stage_unavailable")
        state.update(cost=costs[0], stage=run["id"])
        save(path, state)
    after = state.get("after")
    if after is None or tracked:
        original = call("get_job_log", job_id=result["source_job"])
        require(original["job_id"] == result["source_job"] != run["job_id"] and original["active"] is False
                and original["id"] == run["id"] == state["stage"] and original["count"] == run["count"] == 1,
                "stage_changed")
    if after is None:
        before, menu = menu_frame(call, original), menu_frame(call, run, resumed=True)
        require(matches(before[43:80, 15:126], menu[43:80, 15:126], .96), "role_changed")
        try:
            after = balance(menu)
            source, observed = "retained_menu", run["incidents"][0]["created"]
        except (Halt, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, Halt) and str(exc) != "stp_unclear":
                raise
            after, observed = _live_after(call, path.parent, state, original, run, before, menu)
            source = "live_original"
    if tracked:
        times = _return_time(original, run)
        if times:
            result["entry"] = "returned"
    before = state["before"]
    result["stone_delta"] = after["stones"] - before["stones"]
    expected = {"free": 0, "ticket": 0, "stone": -1}.get(state["sent"][-1])
    require(refilled(state, after) and result["stone_delta"] == expected
            and 0 <= before["stp"] < state["cost"] <= after["maximum"]
            and 10 <= after["maximum"] <= 9999 and 0 <= after["stp"] <= 9999, "check_balance")
    result["refill_observed"] = True
    save_receipt = state.get("after") is None
    if save_receipt:
        state.update(after=after, after_source=source, observed_at=observed)
    if tracked:
        result["charge"] = _charge(state, times)
        if (state.get("entry"), state.get("charge")) != (result["entry"], result["charge"]):
            state.update(entry=result["entry"], charge=result["charge"])
            save_receipt = True
    if save_receipt:
        save(path, state)
    result.update({k: state[k] for k in ("after", "after_source", "observed_at") if k in state})
    return dict(result, status="refill_observed" if tracked and result["charge"] != "compatible" else "recovered")


def settle(phone, state, path):
    if state.get("task"):
        require(phone.completed(state["task"]), "task_pending")
        state.pop("task")
        save(path, state)
        time.sleep(1.5)
    require(not state.get("uncertain"), "dispatch_unconfirmed")
    return state["sent"][-1] if state["sent"] else None


def advance(phone, stage, stages, result, state, path, use_stone, verify):
    require(not state.get("task") and not state.get("uncertain"), "task_pending")
    previous = state["sent"][-1] if state["sent"] else None
    require(state["stage"] == stage["id"] and state["cost"] == stage["stp"]
            and state["device"] == phone.device, "stage_changed")
    for attempt in range(2):
        result.pop("current", None)
        result.pop("view", None)
        frame = phone.frame()
        candidate = state.copy()
        phase = "balance"
        try:
            current = balance(frame)
            result["current"] = current
            require(0 <= current["stp"] < stage["stp"] <= current["maximum"], "check_recovery")
            phase = "choose"
            if not use_stone and state.get("named_shortage") and state["sent"] == ["shortage"]:
                step, row = choose(frame, phone.base, stage, stages, candidate, result, inspect_refill=True)
            else:
                step, row = choose(frame, phone.base, stage, stages, candidate, result)
        except (subprocess.TimeoutExpired, Halt) as exc:
            if (attempt or state.get("attaching") or previous in ("free", "ticket", "stone")
                    or isinstance(exc, Halt) and str(exc) != "unrecognized_intro"):
                raise
            reason = str(exc) if isinstance(exc, Halt) else "TimeoutExpired"
            result.setdefault("read_retries", []).append(dict(sent=len(state["sent"]), phase=phase, reason=reason))
        else:
            state.update(candidate)
            break
    result["view"] = step
    allowed = {None: ("tier", "intro", "shortage", "decline"), "decline": ("cancel", "tier"), "cancel": ("tier",),
               "tier": ("intro", "shortage"),
               "intro": ("shortage",), "shortage": ("free", "ticket")}
    require(step in allowed.get(previous, ()), "unexpected_transition")
    if (state.get("seek_shortage") or state.get("named_shortage")) and previous is None:
        require(step == "shortage", "unexpected_transition")
    if step == "tier" and "price_anchor" in row:
        prefix, _, stars = stage["level"].rpartition(" ")
        refs = [r for v, r in tier_hits(phone.base, stages, read(phone.base))
                if v["id"] == stage["id"] and v.get("stp") == stage["stp"] and v.get("stars") == stars
                and v.get("y") == row["price_anchor"] and norm(r["text"]) == norm(prefix)
                and (r["x"], r["y"]) == (row["x"], row["y"]) and "price_check" in r]
        require(len(refs) == 1, "unconfirmed_price")
    require(use_stone, "inspect_only")
    if step == "shortage":
        state["before"] = result["before"] = current
    if step in ("free", "ticket"):
        require(current["stones"] == state["before"]["stones"] and current["maximum"] == state["before"]["maximum"],
                "balance_changed")
        state["before"] = result["before"] = current
        if step == "ticket":
            result["tickets_before"] = state["tickets_before"]
    verify()
    start = time.monotonic()
    fresh = phone.frame()
    require(matches(frame[125:1070], fresh[125:1070], .98) and balance(fresh) == current, "screen_changed")
    if state.get("named_shortage"):
        confirmed = state.copy()
        again, target = choose(fresh, phone.base, stage, stages, confirmed, result, recheck=True)
        require(again == step and confirmed.get("tickets_before") == state.get("tickets_before")
                and all(target[k] == row[k] for k in ("x", "y", "w", "h")), "screen_changed")
    if step == "tier" and "price_check" in row:
        again, target = choose(fresh, phone.base, stage, stages, state.copy())
        require(again == "tier" and all(target.get(k) == row[k] for k in ("price_check", "x", "y", "w", "h")),
                "screen_changed")
    require(time.monotonic() - start < 3, "screen_stale")
    state["sent"].append(step)
    state["uncertain"] = True
    save(path, state)
    state["task"] = phone.touch(row)
    state.pop("uncertain")
    save(path, state)


def recover(call, directory, job_id, nonce, use_stone, *, require_seek=False, resume_from=None):
    path = directory / f"stp-{job_id}.json"
    result = dict(source_job=job_id, nonce=nonce)
    try:
        state = json.loads(path.read_text()) if path.exists() else dict(nonce=nonce, sent=[])
        require(state["nonce"] == nonce, "use_original_nonce")
        require(not require_seek or not state["sent"] or state.get("seek_shortage") is True, "job_changed")
        result.update({k: state[k] for k in ("before", "after", "sent", "job_id", "tickets_before") if k in state})
        if resume_from is not None:
            require(not use_stone and not require_seek and valid_pre_departure(state, job_id)
                    and state.get("job_id"), "resume_unconfirmed")
            if state["job_id"] == resume_from:
                return _resume_worker(call, result, state, path, resume_from)
            child = state.get("handoffs", {}).get(resume_from, {}).get("job_id")
            require(child, "resume_unconfirmed")
            if child != state["job_id"]:
                return dict(source_job=job_id, nonce=nonce, job_id=child, status="worker_attached", sent=state["sent"])
        inspect_refill = not use_stone and state.get("named_shortage") and state["sent"] == ["shortage"]
        if inspect_refill:
            require(not any(state.get(k) for k in ("attaching", "task", "uncertain", "job_id")), "inspect_only")
        if "job_id" in result:
            return outcome(call, result, state, path)
        if state.get("attaching"):
            recent = call("get_test_diagnostics").get("recent", [])
            require(recent, "resume_unconfirmed")
            if recent[0].get("job_id") != job_id:
                require(len(recent) > 1 and recent[1]["job_id"] == job_id and recent[0]["id"] == state["stage"]
                        and recent[0]["action"] == "run" and recent[0]["count"] == 1, "resume_unconfirmed")
                result["candidate"] = recent[0]["job_id"]
                require(use_stone and (recent[0]["active"] or state.get("refill_done_from") == job_id), "resume_unconfirmed")
                return attach(call, result, state, path)
        job = call("get_job_log", job_id=job_id)
        seek = job.get("seek_shortage") is True
        require(not require_seek or seek, "job_changed")
        if seek:
            require(job.get("job_id") == job_id, "job_changed")
            if not state["sent"]:
                state["seek_shortage"] = True
        require(state.get("seek_shortage", False) is seek, "job_changed")
        require(job.get("action") == "run" and job.get("count") == 1 and job.get("incidents"), "not_single_run")
        require(not job.get("outcome_unknown") and job.get("sent") == 0 and job.get("done") == 0
                and job.get("usage_total", {}).get("battle_ms") == 0
                and all(row.get("phase") not in ("battle", "results") for row in job["incidents"]),
                "battle_already_started")
        check(call, job_id, job["id"])
        scope = call("get_test_scope")
        require(scope.get("all_stages") and scope.get("sync_role") and scope.get("original_device_available"),
                "original_device_unavailable")
        if seek:
            require("device_proof" in scope, "invalid_device_proof")
        stages = [s for s in scope["stages"] if s["id"] == job["id"] and not s.get("expired") and not s.get("unlock")]
        require(len(stages) == 1 and stages[0]["stp"] > 0, "stage_unavailable")
        stage = stages[0]
        base = menu_frame(call, job)
        if state.get("named_shortage") or (norm(stage["title"]) not in norm(stage["level"])
                and not any(row["id"] == stage["id"] and row.get("stp") == stage["stp"]
                            for row in visible_tiers(base, scope["stages"]))):
            require(not seek and job.get("job_id") == job_id and (not state["sent"] or (
                    state.get("named_shortage") == job_id and state.get("level") == stage["level"]
                    and state.get("header_band") in ("preview", "departure")
                    and state.get("before") and state.get("device") and state.get("stage") == stage["id"]
                    and state.get("cost") == stage["stp"])), "job_changed")
            require("device_proof" in scope, "invalid_device_proof")
            level = norm(_literal(stage["level"]))
            require(stage.get("event") and level and "★" not in stage["level"]
                    and norm(stage["title"]) not in norm(stage["level"])
                    and sum(norm(_literal(s.get("level") or "")) == level for s in scope["stages"]) == 1,
                    "need_full_stage_name")
            state.update(named_shortage=job_id, level=stage["level"])
        require(state.setdefault("stage", stage["id"]) == stage["id"]
                and state.setdefault("cost", stage["stp"]) == stage["stp"], "stage_changed")
        phone = Phone(directory, job, base, scope)
        require(state.setdefault("device", phone.device) == phone.device, "device_changed")
        result["sent"] = state["sent"]
        if inspect_refill:
            advance(phone, stage, scope["stages"], result, state.copy(), path, False, None)
            raise Halt("inspect_only")
        for _ in range(7):
            previous = settle(phone, state, path)
            if previous in ("shortage", "free", "ticket", "stone"):
                require(use_stone, "inspect_only")
                resumed = handoff(phone, call, stage, result, state, path)
                if resumed:
                    return resumed
            advance(phone, stage, scope["stages"], result, state, path, use_stone,
                    lambda: check(call, job_id, stage["id"]))
        raise Halt("inspect_screen")
    except Halt as exc:
        result["status"] = str(exc)
    except Exception as exc:
        result["error"] = type(exc).__name__
    return result
