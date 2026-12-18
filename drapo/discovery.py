"""Read the visible event list. Only a matched set of three menus can add a route."""

from datetime import datetime, timezone
from functools import lru_cache
import re
from time import monotonic

import cv2 as cv

from .quests import OK, ROOT, read
from .registration import (
    DATE,
    Unrecognized,
    active_period,
    extract_open,
    identical,
    one,
    profile,
    recognize,
    save,
    title,
)
from .route import Route

BANNED = re.compile(r"ガチャ|交換|ショップ|購入|報酬|受取|課金|販売|チャージ|プレゼント|コイン")
ENTRANCE = re.compile(r"(?:コラボ|スペシャル|スペシャルコラボ|イベント)?ダンジョンへ")
ENTRY_ID = re.compile(r"scan-[a-f0-9]{24}")
DEFAULT_TITLE = "期間限定關卡"
ACTIVITY_WORDS = re.compile(
    r"チャレンジダンジョン|スペシャルダンジョン|タワーダンジョン|特別ダンジョン|コラボダンジョン|限定ダンジョン"
)


def available(folder, snapshot):
    """A removed event must not be runnable by reusing its old id."""
    for key in dict.fromkeys(snapshot.get("keys", [])):
        if not isinstance(key, str) or not ENTRY_ID.fullmatch(key):
            continue
        try:
            yield profile(folder / key, scanned=True)
        except (ValueError, OSError, TypeError, KeyError):
            continue


def listing(rows, now):
    found = []
    for date in sorted(rows, key=lambda x: x["y"]):
        y = date["y"]
        if not (
            270 < y < 1015
            and date["w"] >= 185
            and 218 <= date["x"] + date["w"] / 2 <= 322
            and DATE.search(date["text"])
        ):
            continue
        try:
            end = active_period(date["text"], now)
        except Unrecognized:
            continue
        band = [x for x in rows if 45 < y - x["y"] < 151 and x["x"] < 410]
        if any(BANNED.search(x["text"]) for x in band):
            continue
        captions = [
            x
            for x in band
            if 50 <= y - x["y"] <= 86
            and 100 <= x["x"] < 300
            and x["w"] >= 72
            and 12 <= x["h"] <= 38
            and re.search("[一-龥ァ-ンぁ-ん]", x["text"])
        ]
        caption = captions[0] if len(captions) == 1 else None
        name = re.split(r"ダン[ジシ]ョン", caption["text"])[-1].strip("・！!") if caption else ""
        if not re.fullmatch(r"[一-龥々ァ-ヶぁ-んー0-9A-Za-z・!！?？〜~＆&½/]{2,23}", name):
            name = ""
        points = any(
            14 < y - x["y"] < 44 and 285 < x["x"] < 360 and re.fullmatch(r"[0-9O,]{1,10}P", x["text"])
            for x in rows
        )
        dungeon = caption and re.search(r"ダン[ジシ]ョン", caption["text"])
        found.append(
            dict(
                title=name or DEFAULT_TITLE,
                until=end.isoformat(),
                y=y,
                status="pending" if name and (points or dungeon) else "special",
                locked=[],
                levels=[],
            )
        )
    # Untimed, positively labelled special modes may be displayed but cannot
    # inherit the dates or controls of a nearby banner.
    for row in rows:
        y = row["y"]
        if (
            105 <= y < 988
            and ACTIVITY_WORDS.search(row["text"])
            and not ENTRANCE.fullmatch(row["text"])
            and not BANNED.search(row["text"])
            and not any(0 < item["y"] - y < 165 for item in found)
        ):
            found.append(
                dict(title=row["text"][:32], until=None, y=y, status="special", locked=[], levels=[])
            )
    return found


def candidate(items, item):
    return (
        item["status"] == "pending"
        and sum(other["title"] == item["title"] and other["until"] == item["until"] for other in items)
        == 1
    )


def entry_point(image, rows, name):
    if not any(100 <= r["y"] < 254 and name in r["text"] for r in rows):
        raise Unrecognized("未能核對活動詳情標題。")
    return dungeon_entrance(image, rows)


def dungeon_entrance(image, rows):
    button = one(
        (
            r
            for r in rows
            if ENTRANCE.fullmatch(r["text"])
            and 285 <= r["y"] <= 566
            and 215 <= r["x"] + r["w"] / 2 <= 325
            and r["w"] > 170
        ),
        "這期活動沒有可核對的地下城入口。",
    )
    y = button["y"] + button["h"] // 2
    b, g, red = cv.split(image[y - 25 : y + 25, 93:447])
    if ((red > 90) & (g < 70) & (b < 70)).mean() < 0.11:
        raise Unrecognized("地下城入口未能核對。")
    return button["x"] + button["w"] // 2, y


def locked(rows):
    gates = []
    for row in rows:
        if 270 <= row["x"] <= 296 and 325 <= row["y"] <= 965:
            match = re.fullmatch(r"解放条件難.度★([1-9]\d?)を解除", row["text"])
            if match:
                gates.append(int(match[1]))
    return sorted(set(gates))


def compile_menu(item, images, rows, *, identity, base, folder, now, role_box):
    """Learn every open tier. No selection, stamina spend or confirmation during discovery."""
    if len(images) != 3 or len(rows) != 3 or not all(identity.owns(im) for im in images):
        raise Unrecognized("無法核對活動頁所屬角色。")
    if not candidate(listing(rows[0], now), item):
        raise Unrecognized("活動清單與目標不符。")
    entry_point(images[1], rows[1], item["title"])
    keys = []
    for row in sorted(rows[2], key=lambda x: x["y"]):
        detail = title(row)
        if not detail or detail[0] != item["title"] or not 270 <= row["x"] <= 291:
            continue
        try:
            data, ordered = extract_open(images, rows, now, role_box, *detail)
            if data["until"] != item["until"]:
                continue
            q = save(data, ordered, base, folder, scanned=True)
        except (ValueError, KeyError, cv.error):
            continue
        if q.key not in keys:
            keys.append(q.key)
    return {
        **item,
        "levels": keys,
        "locked": locked(rows[2]),
        "status": "ready" if keys else "unverified",
    }


def snapshot(items, *, source="device", at=None):
    public = [
        {k: v for k, v in r.items() if k in ("title", "until", "status", "locked", "levels")}
        for r in items
    ]
    return {
        "at": at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "rows": public,
        "keys": [k for x in public for k in x.get("levels", [])],
    }


@lru_cache(maxsize=1)
def control_reference():
    return read(ROOT / "event/beginner.png")


def check_departure(route, frame):
    """The first time this confirmation appears, OCR its title and difficulty.

    Match all three controls independently. While the animation settles, keep a
    short-lived template of just this header. No device action originates here.
    """
    image = frame.image
    if image.shape[:2] != (1200, 540):
        image = cv.resize(image, (540, 1200), interpolation=cv.INTER_AREA)
    ref = control_reference()
    if not all(identical(image, ref, b) for b in (OK, (82, 637, 106, 47), (220, 637, 104, 46))):
        return None
    gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    header = gray[142:177, 80:464]
    now = monotonic()
    recent = getattr(route, "departure_header", None)
    if not recent or now - recent[0] > 12 or cv.blur(cv.absdiff(header, recent[1]), (6, 6)).max() > 18:
        if now - getattr(route, "departure_read", -100) < 0.8:
            return None
        route.departure_read = now
        try:
            matches = [
                title(r)
                for r in recognize(image)
                if 143 <= r["y"] <= 160 and 95 < r["x"] < 255 and title(r)
            ]
        except Unrecognized:
            return None
        if matches != [(route.quest.jp, route.quest.difficulty)]:
            route.departure_header = None
            return None
        route.departure_header = monotonic(), header.copy()
    x, y, w, h = OK
    loc = Route.locate(
        gray[y - 5 : y + h + 5, x - 6 : x + w + 6],
        cv.cvtColor(ref[y : y + h, x : x + w], cv.COLOR_BGR2GRAY),
    )
    if loc:
        return "depart", {
            "op": "tap",
            "x": round((loc[0] + x - 6) * frame.width / 540),
            "y": round((loc[1] + y - 5) * frame.height / 1200),
        }
