from base64 import b64decode
from dataclasses import dataclass
import re
import subprocess

import cv2 as cv
import numpy as np

from drapo.device import PACKAGE, decode
from drapo.registration import Unrecognized, clean, recognize
from .menus import CHARGE, CREDENTIALS, SESSION_CONFLICT, Labels
from .menus import UNSAFE as MENU_UNSAFE

TRANSFER_PROBES = frozenset((
    "keyboard", "fields", "ocr_timeout", "ocr_error", "no_completion", "duplicate_completion",
    "isolated_at", "isolated_question", "danger", "denied", "confirm", "negative", "button_count",
    "button_shape", "phrase_position", "other_ok", "row_conflict", "inside_weak", "inside_weak_non_ok",
    "inside_weak_pair", "inside_weak_mismatch", "crop_non_ok", "pair_mismatch",
    "row_external", "row_multiple", "row_strong", "row_digit", "row_control", "row_text", "crop_disagree",
    "panel_missing", "panel_crossing", "panel_control", "panel_text", "panel_wing", "button_conflict",
    "button_text", "background_conflict", "panel_mismatch",
))

TITLE = re.compile(r"機種変更はこちら(?:から)?[〉»▶>→]?")
KEY = re.compile(r"(?:パスキー|(?:pass)?key|引き?継ぎキー):?", re.I)
PASSWORD = re.compile(r"(?:パスワード|password):?", re.I)
UNSAFE = re.compile(
    r"リセット|削除|消去|退会|初期化|課金|購入|支払|パスキー発行|パスワード設定|"
    r"ユーザ[ー]?ID|メール|google|apple|reset|delete|payment|https?://|@",
    re.I,
)
CONTEXT = re.compile(r"機種変更|ユーザー認証|以前の端末|引き?継ぎ|データ移行")
DENIED = re.compile(
    r"間違|誤り|入力エラー|一致しません|正しくありません|認証失敗|"
    r"失敗しました|有効期限切れ|違います|正しい.*入力|無効です"
)
CONFIRM = re.compile(r"(?:本当に)?機種変更を(?:行って|実行して|して)よろしいですか[?。]?")
COMPLETE = re.compile(
    r"(?:ユーザー情報の?変更|機種変更|引き?継ぎ)(?:が|は)?完了(?:致しました|いたしました|しました)?(?=[。!！]|$)"
)
SUBMIT = re.compile(r"OK|引き?継ぐ|機種変更(?:を行う|する)|移行する", re.I)
BUTTON_CONTROL = re.compile(r"yes|no|cancel|close|back|はい|戻る|閉じる|次へ|決定|同意|[xyn×✕]", re.I)
IME = {
    "com.google.android.inputmethod.latin",
    "com.android.inputmethod.latin",
    "com.google.android.inputmethod.japanese",
}
INVALID = "未能核對日版遊戲、引繼畫面或輸入欄，已停止操作。"


@dataclass(frozen=True)
class Field:
    point: tuple
    filled: bool
    focused: bool


@dataclass(frozen=True)
class Page:
    kind: str
    target: tuple | None = None
    fields: tuple = ()
    source: str = ""
    start: tuple | None = None
    completion: str = ""
    completion_box: tuple = ()
    completion_panel: tuple = ()

    def matches(self, other):
        if self.completion:
            return self == other
        if (self.kind, self.source, len(self.fields)) != (other.kind, other.source, len(other.fields)):
            return False

        def near(a, b):
            return a == b or (a and b and max(abs(x - y) for x, y in zip(a, b)) <= 5)

        return bool(
            near(self.target, other.target)
            and near(self.start, other.start)
            and all(
                near(a.point, b.point) and (a.focused, a.filled) == (b.focused, b.filled)
                for a, b in zip(self.fields, other.fields)
            )
        )


UNKNOWN = Page("unknown")
BLOCKED = Page("blocked")


def reject(probe, reason, default=BLOCKED):
    if probe is None:
        return default
    probe["reason"] = reason
    return BLOCKED


def unsafe_reason(words, text):
    if ("@" in words and text.count("@") == 1 and not UNSAFE.search(text.replace("@", ""))
            and not re.search(r"[\w.+%-]@|@[\w.+%-]|[?？]", text, re.ASCII)):
        return "isolated_at"
    return "danger"


def single(points):
    points = set(points)
    return next(iter(points)) if len(points) == 1 else None


def node_center(node):
    x, y, right, bottom = node["b"]
    if not (
        all(type(n) is int for n in node["b"]) and 0 <= x < right <= 1080 and 0 <= y < bottom <= 2400
    ):
        raise Unrecognized(INVALID)
    return ((x + right) // 4, (y + bottom) // 4)


def field_kind(text):
    return 1 if KEY.fullmatch(text) else 2 if PASSWORD.fullmatch(text) else 0


def native(nodes):
    labels, edits, buttons = [], [], []
    keyboard = False
    for n in nodes:
        if n.get("pkg") in IME:
            keyboard = True
            continue
        edit = n.get("class") == "android.widget.EditText"
        if n.get("pkg") != PACKAGE:
            if n.get("focused") or edit or n.get("click") and n.get("pkg") != "com.android.systemui":
                raise Unrecognized(INVALID)
            continue
        if not n.get("b") or n.get("disabled"):
            if edit:
                raise Unrecognized(INVALID)
            continue
        if not (edit or n.get("text") or n.get("desc")):
            continue
        x, y = node_center(n)
        if edit:
            hint = clean(n.get("hint") or n.get("desc") or "")
            ident = clean(n.get("id", "").split("/")[-1]).lower()
            value = n.get("text") or ""
            kind = field_kind(hint) or field_kind(ident) or field_kind(clean(value))
            filled = bool(value and not field_kind(clean(value)))
            edits.append((x, y, kind, filled, n.get("focused") is True, n.get("password") is True))
        else:
            for s in {clean(n.get("text") or ""), clean(n.get("desc") or "")} - {""}:
                labels.append((s, x, y))
                if n.get("click") or n.get("class") == "android.widget.Button":
                    buttons.append((s, x, y))
    return labels, sorted(edits, key=lambda n: n[1]), buttons, keyboard


def rectangles(image):
    white = cv.inRange(image, (196, 196, 196), (255, 255, 255))
    bars = []
    for contour in cv.findContours(white, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)[0]:
        x, y, w, h = cv.boundingRect(contour)
        if (
            180 <= w <= 465
            and 16 <= h <= 74
            and 4 * h <= w
            and 208 <= y <= 910
            and abs(x + w / 2 - 270) <= 65
            and cv.contourArea(contour) > w * h * 0.82
        ):
            ink = white[y + 3 : y + h - 3, x + 4 : x + w - 4] == 0
            columns = np.count_nonzero(ink.any(axis=0))
            bars.append((x, y, w, h, columns > 4, 1 <= columns <= 4 and ink.sum() >= 8))
    return sorted(bars, key=lambda b: b[1])


def line(crop, lang, *, scale=3):
    large = cv.resize(crop, None, fx=scale, fy=scale, interpolation=cv.INTER_CUBIC)
    src = cv.copyMakeBorder(large, 20, 20, 20, 20, cv.BORDER_CONSTANT, value=255)
    res = subprocess.run(
        ["/usr/bin/tesseract", "stdin", "stdout", "-l", lang, "--psm", "7"],
        input=cv.imencode(".png", src)[1].tobytes(),
        capture_output=True,
        timeout=4,
        check=True,
        env={"PATH": "/usr/bin:/bin", "OMP_THREAD_LIMIT": "1", "LANG": "C.UTF-8"},
    )
    return clean(res.stdout.decode("utf-8"))


def title_button(image):
    mask = cv.inRange(image, (145, 145, 145), (255, 255, 255))
    mask[:785, :] = mask[1154:, :] = mask[:, :260] = 0
    groups = cv.morphologyEx(mask, cv.MORPH_CLOSE, np.ones((3, 9), np.uint8))
    hits = []
    for contour in cv.findContours(groups, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)[0]:
        x, y, w, h = cv.boundingRect(contour)
        if 105 <= w <= 235 and 11 <= h <= 34 and 425 <= x + w <= 538:
            hits.append((x, y, w, h))
    points = []
    if len(hits) <= 3:
        for x, y, w, h in hits:
            crop = 255 - mask[y - 6 : y + h + 6, x - 6 : x + w + 6]
            if TITLE.fullmatch(line(crop, "jpn")):
                points.append((x + w // 2, y + h // 2))
    return single(points)


def red_boxes(image):
    red = cv.inRange(image, (0, 0, 116), (95, 100, 255))
    groups = cv.morphologyEx(red, cv.MORPH_CLOSE, np.ones((15, 36), np.uint8))
    for contour in cv.findContours(groups, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)[0]:
        x, y, w, h = cv.boundingRect(contour)
        yield x + w // 2, y + h // 2, w, h


def red_ok(image, after):
    glyphs = cv.inRange(image, (115, 115, 115), (255, 255, 255))
    candidates = []
    for a, b, w, h in red_boxes(image):
        if 60 <= w <= 158 and 18 <= h <= 85 and 230 <= a <= 435 and after + 12 < b < 987:
            candidates.append((a, b))
    if len(candidates) != 1:
        return None
    a, b = candidates[0]
    if line(255 - glyphs[b - 24 : b + 24, a - 35 : a + 35], "eng").upper() == "OK":
        return a, b


def completion_panel(image, rows, phrase, box):
    x, y, w, h = box
    bright = cv.inRange(image, (110,) * 3, (255,) * 3)
    closed = cv.morphologyEx(bright, cv.MORPH_CLOSE, np.ones((4, 12), np.uint8))
    contours, tree = cv.findContours(closed, cv.RETR_TREE, cv.CHAIN_APPROX_SIMPLE)
    found = []
    for i, hole in enumerate(contours):
        parent = tree[0, i, 3]
        if parent < 0:
            continue
        outer = contours[parent]
        inner = cv.boundingRect(hole)
        if inner[2] <= w or inner[3] <= h or cv.contourArea(hole) < .9 * inner[2] * inner[3]:
            continue
        a, b, width, height = cv.boundingRect(outer)
        if cv.contourArea(outer) < .9 * width * height or min(a, b, 540-a-width, 1200-b-height) <= 0:
            continue
        rim = bright[b:b+height, a:a+width] != 0
        if min(max(edge.mean(1)) for edge in (rim[:6], rim[-6:], rim.T[:6], rim.T[-6:])) < .75:
            continue

        def inside(left, top, rw, rh):
            return all(cv.pointPolygonTest(hole, (cx, cy), False) > 0
                       for cx in (left, left+rw-1) for cy in (top, top+rh-1))

        if not inside(x-w//2, y-h//2, w, h):
            continue
        words = "".join(r["text"] for r in rows if r["confidence"] >= .5 and r["y"] + r["h"] <= y-h//2
                        and inside(r["x"], r["y"], r["w"], r["h"]))
        if phrase in words:
            found.append(((a, b, width, height), inner))
    return found[0] if len(found) == 1 else ()


def button_text_issue(row):
    word = row["text"]
    if word == "OK":
        return
    if not 0 <= row["confidence"] < .5:
        return "row_strong"
    if any(c.isnumeric() for c in word):
        return "row_digit"
    if BUTTON_CONTROL.fullmatch(word):
        return "row_control"
    if len(word) != 1:
        return "row_text"
    if not re.fullmatch(r"[A-Za-zぁ-んァ-ヶ.。·]", word):
        return "row_control"


def panel_conflict(image, panel, box, band):
    if not panel:
        return "panel_missing"
    (a, _, width, _), (p, q, pw, ph) = panel
    x, y, w, h = box
    left, top = x-w//2, y-h//2
    start = p + 6
    strip = image[top:top+h, start:p+pw-6]
    red = cv.inRange(strip, (0, 0, 116), (95, 100, 255))
    main = 0
    for u, _, rw, rh, area in cv.connectedComponentsWithStats(red)[2][1:]:
        if area == 1:
            continue
        if start+u < left-1 or start+u+rw > left+w+1:
            return "button_conflict"
        main += int(rw >= .75*w and rh >= .75*h)
    if main != 1:
        return "button_conflict"
    origin = max(q+6, top-h)
    bright = cv.inRange(image[origin:min(q+ph-6, top+2*h), start:p+pw-6], (125,)*3, (255,)*3)
    edge_left, edge_right = left, left+w
    marks = []
    for u, v, rw, rh, area in cv.connectedComponentsWithStats(bright)[2][1:]:
        u, v = start + u, origin + v
        if area == 1 or v >= top+h or v+rh <= top:
            continue
        if (.8*w <= rw <= 1.25*w and abs(u+rw//2-x) <= w//6
                and (v <= top and v+rh <= y or v+rh >= top+h and v >= y)):
            edge_left, edge_right = min(edge_left, u), max(edge_right, u+rw)
            continue
        marks.append((u, v, rw, rh))
    glyphs = []
    for u, v, rw, rh in marks:
        if (rw <= 2 and rh >= 3*rw and
                (edge_left <= u and u+rw <= left or left+w <= u and u+rw <= edge_right)):
            continue
        if u < left or u+rw > left+w:
            return "panel_wing"
        if u < x-30 or u+rw > x+30 or v < y-15 or v+rh > y+15:
            return "button_conflict"
        glyphs.append((u, v, u+rw, v+rh))
    if len(glyphs) != 2:
        return "button_conflict"
    seen = False
    for r in band:
        word = r["text"]
        l, t, right, bottom = r["x"], r["y"], r["x"]+r["w"], r["y"]+r["h"]
        if BUTTON_CONTROL.fullmatch(word):
            return "panel_control"
        if right <= a or l >= a+width:
            if BUTTON_CONTROL.fullmatch(word.strip("!！。.")):
                return "panel_control"
            if not 0 <= r["confidence"] < .5 or any(c.isnumeric() for c in word):
                return "background_conflict"
            continue
        if l < p or t < q or right > p+pw or bottom > q+ph:
            return "panel_crossing"
        if (l < left-1 or right > left+w+1 or t < top-1 or bottom > top+h+1
                or not any(l < x2 and x1 < right and t < y2 and y1 < bottom for x1, y1, x2, y2 in glyphs)):
            return "panel_text"
        if seen or button_text_issue(r):
            return "button_text"
        seen = True


def completed_dialog(image, labels, rows, phrase, probe=None):
    observed = [r for r in rows if 150 <= r["y"] + r["h"] // 2 < 987]
    words = [r["text"] for r in observed]
    text = "".join(words)
    if DENIED.search(text):
        return reject(probe, "denied")
    if CONFIRM.search(text) or re.search(r"最終確認|よろしい|キャンセル|変更しますか", text):
        return reject(probe, "confirm")
    if re.search(r"失敗|エラー|未完了|待ちください|いいえ|中止|ていません|しません|ではありません", text):
        return reject(probe, "negative")
    if (any(pattern.search(text) for pattern in (CHARGE, CREDENTIALS, SESSION_CONFLICT))
            or re.search(r"認証|発行", text)):
        return reject(probe, "danger")
    if UNSAFE.search(text):
        return reject(probe, unsafe_reason(words, text))
    if re.search(r"[?？]", text):
        isolated = any(s in ("?", "？") for s in words) and len(re.findall(r"[?？]", text)) == 1
        return reject(probe, "isolated_question" if isolated else "confirm")
    if not phrase:
        if any(MENU_UNSAFE.search(r["text"]) for r in rows):
            return reject(probe, "danger")
        return UNKNOWN
    boxes = [(x, y, w, h) for x, y, w, h in red_boxes(image)
             if 51 <= w <= 190 and 18 <= h <= 90 and 422 < y < 987]
    if len(boxes) != 1:
        return reject(probe, "button_count", UNKNOWN)
    x, y, w, h = boxes[0]
    if not (90 < x < 460 and 60 <= w <= 158 and 30 <= h <= 85):
        return reject(probe, "button_shape", UNKNOWN)
    above = "".join(s for s, _, b in labels if 150 <= b < y - h // 2 and not TITLE.fullmatch(s))
    if phrase not in above:
        return reject(probe, "phrase_position", UNKNOWN)
    points = [(r["x"] + r["w"] // 2, r["y"] + r["h"] // 2) for r in observed if r["text"] == "OK"]
    if len(points) > 1 or any(abs(x-a) > w//2 or abs(y-b) > h//2 for a, b in points):
        return reject(probe, "other_ok")
    if any(r["text"] != "OK" and SUBMIT.fullmatch(r["text"]) for r in observed):
        return reject(probe, "row_control")
    panel = ()
    if probe is None:
        band = [r for r in observed if abs(r["y"] + r["h"] // 2 - y) <= h // 2]
    else:
        panel = completion_panel(image, rows, phrase, boxes[0])
        top = y - h // 2
        band = [r for r in rows if r["y"] < top + h and r["y"] + r["h"] > top]
    if probe is not None and (len(band) > 1 or any(
            not (x-30 <= r["x"] < r["x"]+r["w"] <= x+30 and y-15 <= r["y"] < r["y"]+r["h"] <= y+15)
            for r in band)):
        reason = panel_conflict(image, panel, boxes[0], band)
        if reason:
            return reject(probe, reason)
    elif len(band) > 1:
        return BLOCKED
    elif band and band[0]["text"] != "OK":
        if probe is None:
            return BLOCKED
        if reason := button_text_issue(band[0]):
            return reject(probe, reason)
    button = image[y-15:y+15, x-30:x+30]
    ink = 255 - cv.inRange(button, (115,)*3, (255,)*3)
    first = line(ink, "eng", scale=6)
    if probe is not None:
        gray = cv.cvtColor(button, cv.COLOR_BGR2GRAY)
        contrast = cv.threshold(gray, 0, 255, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)[1]
        if line(contrast, "eng", scale=6) != first:
            return reject(probe, "crop_disagree")
    if first != "OK":
        return reject(probe, "crop_non_ok", UNKNOWN)
    return Page("complete", (x, y), completion=phrase, completion_box=boxes[0] if probe is not None else (),
                completion_panel=panel)


def labelled(labels, x, y):
    return single(
        field_kind(s)
        for s, a, b in labels
        if field_kind(s) and x - 220 <= a <= x + 65 and 9 <= y - b <= 78
    )


def targets(edits, bars, labels, keyboard):
    fields = []
    if edits:
        for i, (x, y, kind, filled, focused, secret) in enumerate(edits, 1):
            if (
                not 45 <= x <= 495
                or not 200 <= y <= 960
                or i > 2
                or (kind or labelled(labels, x, y)) != i
                or secret != (i == 2)
                or kind
                and labelled(labels, x, y) not in (None, i)
            ):
                return ()
            fields.append(Field((x, y), filled, focused))
    else:
        for i, (x, y, w, h, filled, caret) in enumerate(bars, 1):
            cx, cy = x + w // 2, y + h // 2
            if i > 2 or labelled(labels, cx, cy) != i:
                return ()
            fields.append(Field((cx, cy), filled, caret and keyboard))
    if len(fields) != 2:
        return ()
    first, second = (f.point for f in fields)
    if abs(first[0] - second[0]) > 30 or not 32 <= second[1] - first[1] <= 220:
        return ()
    if sum(f.focused for f in fields) > 1:
        return ()
    return tuple(fields)


def classify(labels, edits, buttons, keyboard, *, image=None, bars=(), rows=(), submitted=False, probe=None):
    center = [s for s, _, y in labels if 150 <= y <= 960 and not TITLE.fullmatch(s)]
    body = "".join(center)
    if UNSAFE.search(body):
        return reject(probe, unsafe_reason(center, body))
    if DENIED.search(body):
        return reject(probe, "denied", Page("rejected"))
    completion = COMPLETE.findall("".join(s for s in center if s.upper() != "OK"))
    if submitted and (completion or probe is not None):
        if keyboard or edits or bars:
            return reject(probe, "keyboard" if keyboard else "fields")
        if len(completion) > 1:
            return reject(probe, "duplicate_completion")
        if image is None or not rows:
            return BLOCKED if completion else UNKNOWN
        return completed_dialog(image, labels, rows, completion[0] if completion else None, probe)

    def submit(below):
        points = [
            (x, y)
            for s, x, y in buttons
            if SUBMIT.fullmatch(s) and 90 < x < 460 and below + 10 < y < 990
        ]
        if not points and image is not None:
            return red_ok(image, below)
        return single(points)

    if (
        image is not None
        and "最終確認" in body
        and "以前の端末" in body
        and not CONFIRM.search(body)
        and not edits
        and not bars
    ):
        prompt = np.full(image.shape[:2], 255, np.uint8)
        prompt[300:535, 75:465] = 255 - cv.inRange(image[300:535, 75:465], (120,) * 3, (255,) * 3)
        body += "".join(r["text"] for r in recognize(prompt) if r["confidence"] >= 0.65)
        if UNSAFE.search(body):
            return BLOCKED
    if CONFIRM.search(body) and not edits and not bars:
        if ("最終確認" in body or "以前の端末" in body) and "変更" in body:
            return Page("confirm", submit(480))
        return BLOCKED
    if not edits and not bars and completion:
        if (keyboard or re.search(r"最終確認|よろしいですか|キャンセル", body)
                or any(SUBMIT.fullmatch(s) and s.upper() != "OK" for s, _, _ in buttons)):
            return BLOCKED
        target = submit(410)
        return Page("complete", target) if target else UNKNOWN
    if edits or bars or re.search(r"passkey|password|パスキー|パスワード|ユーザー認証", body, re.I):
        if not CONTEXT.search(body):
            return BLOCKED
        fields = targets(edits, bars, labels, keyboard)
        if not fields:
            return BLOCKED
        return Page("form", submit(fields[-1].point[1]), fields, "native" if edits else "canvas")
    if keyboard or re.search(r"最終確認|変更しますか|よろしいですか|認証|発行|キャンセル", body):
        return BLOCKED
    if image is not None:
        try:
            menu = Labels(image, rows, transfer=True)
            if menu.home():
                return Page("home")
            login = menu.login()
            if login and login.cue == "daily_bonus":
                return Page("bonus", login.target)
        except Unrecognized:
            return BLOCKED
    titles = [(x, y) for s, x, y in buttons if TITLE.fullmatch(s) and x >= 285 and 780 <= y < 1150]
    start = single(
        (x, y)
        for s, x, y in labels
        if re.fullmatch("tap!?screen!?", s, re.I) and 100 <= x <= 440 and 540 <= y < 940
    )
    if (
        not titles
        and image is not None
        and (
            "asobism" in body.lower()
            or start
            or any("asobism" in s.lower() or "変更は" in s for s, _, _ in labels)
        )
    ):
        found = title_button(image)
        if found:
            titles.append(found)
    point = single(titles)
    if point:
        return Page("title", point, start=start)
    return UNKNOWN


def read(data):
    if (
        not isinstance(data, dict)
        or data.get("package") != PACKAGE
        or type(data.get("seq")) is not int
        or data["seq"] < 0
        or data.get("screen", {}).get("w") != 1080
        or data.get("screen", {}).get("h") != 2400
        or not isinstance(data.get("ui"), list)
        or len(data["ui"]) > 500
        or data.get("ui_error")
    ):
        raise Unrecognized(INVALID)
    labels, edits, buttons, keyboard = native(data["ui"])
    page = classify(labels, edits, buttons, keyboard)
    if page != UNKNOWN:
        return page
    image = decode(b64decode(data["image"]["data"], validate=True))
    if abs(image.shape[1] / image.shape[0] - 0.45) > 0.01:
        raise Unrecognized(INVALID)
    image = cv.resize(image, (540, 1200), interpolation=cv.INTER_AREA)
    bars = rectangles(image)
    for x, y, w, h, *_ in bars:
        image[y : y + h, x : x + w] = 255
    rows = recognize(image)
    marked = [
        (r["text"], r["x"] + r["w"] // 2, r["y"] + r["h"] // 2) for r in rows if r["confidence"] >= 0.5
    ]
    return classify(marked, (), marked, keyboard, image=image, bars=bars, rows=rows)
