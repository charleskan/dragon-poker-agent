"""Read dated event banners and validate local dungeon controls."""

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
        y, centre = date["y"], date["x"] + date["w"] / 2
        if not (
            180 <= y < 1060
            and date["w"] >= 185
            and 0 <= date["x"] and date["x"] + date["w"] <= 540
            and DATE.search(date["text"])
        ):
            continue
        try:
            end = active_period(date["text"], now)
        except Unrecognized:
            continue
        band = [x for x in rows if 105 <= x["y"] and 40 < y - x["y"] < 151 and x["x"] < 410]
        if any(BANNED.search(x["text"]) for x in band):
            continue
        captions = [
            x
            for x in band
            if 45 <= y - x["y"] <= 100
            and abs(x["x"] + x["w"] / 2 - centre) <= 85
            and x["w"] >= 72
            and 12 <= x["h"] <= 38
            and re.search("[一-龥ァ-ンぁ-ん]", x["text"])
        ]
        caption = captions[0] if len(captions) == 1 else None
        name = re.split(r"ダン[ジシ]ョン", caption["text"])[-1].strip("・！!") if caption else ""
        if not re.fullmatch(r"[一-龥々ァ-ヶぁ-んー0-9A-Za-z・!！?？〜~＆&½/]{2,23}", name):
            name = ""
        points = any(
            14 < y - x["y"] < 44 and 15 < x["x"] - centre < 95 and re.fullmatch(r"[0-9O,]{1,10}P", x["text"])
            for x in rows
        )
        dungeon = caption and re.search(r"ダン[ジシ]ョン", caption["text"])
        item = dict(title=name or DEFAULT_TITLE, until=end.isoformat(), y=y, locked=[], levels=[],
                    status="pending" if name and (points or dungeon) else "special")
        # The date and caption anchor this banner only for the current frame.
        if name:
            item["bounds"] = (
                min(caption["x"], date["x"]), max(105, caption["y"] - 65),
                max(caption["x"] + caption["w"], date["x"] + date["w"]), y - 16,
            )
        found.append(item)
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


def detail_header(rows, name):
    """Require the event's complete title and reject similar names."""
    labels = [r for r in rows if 100 <= r["y"] < 1060
              and re.split(r"ダン[ジシ]ョン", r["text"])[-1].strip("・！!") == name]
    if name and len(labels) == 1:
        return labels[0]


def detail_controls(image, rows, name):
    header = detail_header(rows, name)
    if not header:
        raise Unrecognized("未能核對活動詳情標題。")
    button = _entrance(image, rows)
    if header["y"] + header["h"] >= button["y"]:
        raise Unrecognized("活動入口與標題不符。")
    return header, button


def _entrance(image, rows):
    button = one(
        (
            r
            for r in rows
            if ENTRANCE.fullmatch(r["text"])
            and 130 <= r["y"] <= 1020
            and 0 <= r["x"] and r["x"] + r["w"] <= 540
            and r["w"] > 170
        ),
        "這期活動沒有可核對的地下城入口。",
    )
    y = button["y"] + button["h"] // 2
    x = button["x"]
    b, g, red = cv.split(image[y - 25 : y + 25, x:x + button["w"]])
    if ((red > 90) & (g < 70) & (b < 70)).mean() < 0.11:
        raise Unrecognized("地下城入口未能核對。")
    return button


def _centre(button):
    return button["x"] + button["w"] // 2, button["y"] + button["h"] // 2


def entry_point(image, rows, name):
    return _centre(detail_controls(image, rows, name)[1])


def dungeon_entrance(image, rows):
    return _centre(_entrance(image, rows))


def locked(rows):
    gates = []
    for row in rows:
        if 105 <= row["y"] < 1060:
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
