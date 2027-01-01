from base64 import b64decode
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
import re
import subprocess
from unicodedata import normalize as unicode_normalize

import cv2 as cv
import numpy as np

from drapo.device import PACKAGE, decode
from drapo.linux_ocr import BUTTON_RIM, PANEL_LAYOUT, PANEL_MARKS, literal_button
from drapo.registration import Unrecognized, clean, recognize
from .menus import CHARGE, CREDENTIALS, SESSION_CONFLICT, Labels
from .menus import UNSAFE as MENU_UNSAFE

OPERATOR_RECHECK = object()
OPERATOR_HEADING = object()
TRANSFER_CHECKS = frozenset((
    "panel", "red", "rim", "wings", "glyphs", "text", "external", "crossing",
    "control", "strong", "digit", "center", "fragment", "words", "crop1", "crop2",
    "wing_far", "band_single", "band_ok", "band_center", "band_covers", "frame_single",
    "frame_button", "frame_covers", "frame_ok", "frame_bracket", "frame_case", "frame_extra",
    "frame_ascii", "frame_japanese",
    "band_inside", "button_single", "button_ok", "button_inside", "button_center", "button_covers",
    "frame_conflict", "crop_conflict", "wing_outside", "wing_detached", "glyph_pair",
    "frame_marks", "frame_letters", "frame_numeric_or_jp", "frame_danger",
    "crop_marks", "crop_letters", "crop_numeric_or_jp", "crop_danger",
    "frame_rim", "frame_pair", "frame_print", "frame_control", "frame_opposed",
    "frame_ordered_ok", "frame_other_letter", "frame_other_text", "frame_other_symbol", "frame_layout",
    "frame_single_word", "frame_affix_p", "frame_affix_s", "frame_affix_other",
    "heading_body_exact", "heading_body_confident", "heading_body_position", "heading_extra_inside",
    "tail_single", "tail_below", "tail_rim", "tail_blank", "panel_match", "tail_control", "tail_submit",
    "tail_digit", "tail_symbol", "tail_digit_outside", "tail_clear",
    "frame_center_conflict", "reference_match", "background_border", "background_risk", "background_join",
))
TRANSFER_PROBES = frozenset((
    "keyboard", "fields", "ocr_timeout", "ocr_error", "no_completion", "duplicate_completion",
    "isolated_at", "isolated_question", "danger", "denied", "confirm", "negative", "button_count",
    "button_shape", "phrase_position", "other_ok", "row_conflict", "inside_weak", "inside_weak_non_ok",
    "inside_weak_pair", "inside_weak_mismatch", "crop_non_ok", "pair_mismatch",
    "row_external", "row_multiple", "row_strong", "row_digit", "row_control", "row_text", "crop_disagree",
    "panel_missing", "panel_crossing", "panel_control", "panel_text", "panel_wing", "button_conflict",
    "button_text", "background_conflict", "panel_mismatch", "band_conflict", "button_read",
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
SUCCESS_TITLE = re.compile(r"ユーザー情報の?変更完了")
SUCCESS_BODY = re.compile(r"(ユーザー情報の?変更(?:が|は)?完了(?:致しました|いたしました|しました))[。!！]?")
SUBMIT = re.compile(r"OK|引き?継ぐ|機種変更(?:を行う|する)|移行する", re.I)
BUTTON_CONTROL = re.compile(r"yes|no|cancel|close|back|はい|戻る|閉じる|次へ|決定|同意|[xyn×✕]", re.I)
BRACKET_OK = frozenset(("(OK)", "[OK]", "{OK}", "【OK】", "「OK」", "『OK』", "〈OK〉", "《OK》"))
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


def inside(hole, left, top, width, height):
    return all(cv.pointPolygonTest(hole, (float(cx), float(cy)), False) > 0
               for cx in (left, left+width-1) for cy in (top, top+height-1))


def completion_panels(image, box):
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
        if (inner[1]+6 >= y-h//2 or inner[2] <= w or inner[3] <= h
                or cv.contourArea(hole) < .9 * inner[2] * inner[3]):
            continue
        a, b, width, height = cv.boundingRect(outer)
        if cv.contourArea(outer) < .9 * width * height or min(a, b, 540-a-width, 1200-b-height) <= 0:
            continue
        rim = bright[b:b+height, a:a+width] != 0
        if min(max(edge.mean(1)) for edge in (rim[:6], rim[-6:], rim.T[:6], rim.T[-6:])) < .75:
            continue

        if inside(hole, x-w//2, y-h//2, w, h):
            found.append((((a, b, width, height), inner), hole, outer))
    return found


def refill_panel(screen):
    return check_refill_panel(screen)[0]


def _control_edges(control):
    x, y, w, h = control
    l, t = x-w//2, y-h//2
    return l, t, l+w, t+h


def check_refill_panel(screen, anchor=None):
    panels = completion_panels(screen, (270, 600, 1, 1))
    if rectangles(screen):
        return None, "rectangles"
    if len(panels) > 1:
        return None, "multiple"
    if panels:
        (_, box), hole, _ = panels[0]
    elif anchor is not None:
        box, hole, _ = anchor
    else:
        return None, "empty"
    x, y, w, h = box
    if (not (150 <= w <= 510 and 70 <= h <= 420 and abs(x+w/2-270) <= 45 and abs(y+h/2-600) <= 80)
            or anchor is not None and any(abs(a-b) > 2 for a, b in zip(box, anchor[0]))):
        return None, "geometry"
    controls = []
    for a, b, width, height in red_boxes(screen):
        left, top = a-width//2, b-height//2
        if (width < 45 or height < 20 or left >= x+w or top >= y+h or left+width <= x or top+height <= y):
            continue
        if controls or not inside(hole, left, top, width, height):
            return None, "controls"
        controls.append((a, b, width, height))
    if anchor is not None:
        prior = anchor[2]
        if (len(controls) != len(prior) or controls and any(
                abs(a-b) > 2 for a, b in zip(_control_edges(controls[0]), _control_edges(prior[0])))):
            return None, "controls"
    return (box, hole, controls), None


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


def button_row(crop, *, psm=7):
    large = cv.resize(crop, None, fx=3, fy=3, interpolation=cv.INTER_CUBIC)
    result = subprocess.run(
        ["/usr/bin/tesseract", "stdin", "stdout", "-l", "eng", "--psm", str(psm), "tsv"],
        input=cv.imencode(".png", large)[1].tobytes(),
        capture_output=True, timeout=1.8, check=True,
        env={"PATH": "/usr/bin:/bin", "OMP_THREAD_LIMIT": "1", "LANG": "C.UTF-8"},
    )
    words = []
    for row in result.stdout.decode("utf-8").splitlines():
        fields = row.split("\t", 11)
        if fields[0] != "5":
            continue
        if len(fields) != 12 or not all(s.isdecimal() for s in fields[6:10]):
            return []
        if fields[-1].strip():
            x, y, w, h = map(int, fields[6:10])
            if not w or not h or x+w > large.shape[1] or y+h > large.shape[0]:
                return []
            words.append((fields[-1], x/3, y/3, w/3, h/3))
    return words


def covers_glyphs(glyphs, left, top, right, bottom):
    return len(glyphs) == 2 and all(left <= (u+r)/2 < right and top <= (v+b)/2 < bottom
                                    and 2*(bottom-top) >= b-v for u, v, r, b in glyphs)


def word_location(words, start, top, bounds, glyphs, checks, prefix):
    checks[prefix + "_single"] = len(words) == 1
    if len(words) != 1:
        return ()
    word, u, v, w, h = words[0]
    l, t = start+u, top+v
    r, b = l+w, t+h
    checks[prefix + "_ok"] = word == "OK"
    checks[prefix + "_inside"] = bool(bounds and bounds[0] <= l < r <= bounds[2] and bounds[1] <= t < b <= bounds[3])
    checks[prefix + "_covers"] = covers_glyphs(glyphs, l, t, r, b)
    checks[prefix + "_center"] = len(glyphs) == 2 and bool(
        (glyphs[0][0]+glyphs[0][2])/2 <= l+w/2 <= (glyphs[1][0]+glyphs[1][2])/2
        and all(y1 <= t+h/2 < y2 for _, y1, _, y2 in glyphs))
    if all(checks[prefix + key] for key in ("_ok", "_inside", "_covers", "_center")):
        return l, t, r, b
    return ()


def check_button_row(image, panel, box, bounds, glyphs, checks):
    p, q, pw, ph = panel[1]
    _, y, _, h = box
    start, top = p+6, max(q+6, y-h//2-h//3)
    end = min(q+ph-6, y-h//2+h+h//3)
    words = button_row(image[top:end, start:p+pw-6])
    return word_location(words, start, top, bounds, glyphs, checks, "band")


def check_button_word(image, face, glyphs, checks):
    left, top, right, bottom, _ = face
    y1 = min(g[1] for g in glyphs)
    y2 = max(g[3] for g in glyphs)
    pad = (y2-y1)//2
    x1, x2 = max(left+1, glyphs[0][0]-pad), min(right-1, glyphs[1][2]+pad)
    y1, y2 = max(top+1, y1-pad), min(bottom-1, y2+pad)
    words = button_row(image[y1:y2, x1:x2], psm=8)
    return word_location(words, x1, y1, (x1, y1, x2, y2), glyphs, checks, "button")


def reads_inside(row, face, *locations):
    left, top, right, bottom, rim = face
    x, y = row["x"], row["y"]
    return all(left < l < r < right and top < t < b < bottom
               and x <= l and r <= x+row["w"] and y <= t and b <= y+row["h"]
               and inside(rim, l, t, r-l, b-t) for l, t, r, b in locations)


def panel_button(image, panel, box, band, checks):
    p, q, pw, ph = panel[1]
    x, y, w, h = box
    top, start = y-h//2, p+6
    origin = max(q+6, top-h)
    strip = image[origin:min(q+ph-6, top+2*h), start:p+pw-6]
    lane = slice(top-origin, top-origin+h)
    red = cv.inRange(strip[lane], (0, 0, 116), (95, 100, 255))
    main = [(u, rw) for u, _, rw, rh, _ in cv.connectedComponentsWithStats(red)[2][1:]
            if rw >= .75*w and rh >= .75*h and abs(start+u+rw//2-x) <= w//8]
    checks["red"] = len(main) == 1
    if not checks["red"]:
        return "button_conflict", [], (), ()
    left, width = map(int, main[0])
    right = left+width
    gray = cv.cvtColor(strip, cv.COLOR_BGR2GRAY)
    edges = cv.Canny(gray, 45, 110)
    contours, tree = cv.findContours(edges, cv.RETR_TREE, cv.CHAIN_APPROX_SIMPLE)
    detached = False
    for i, contour in enumerate(contours):
        u, v, rw, rh = cv.boundingRect(contour)
        if (tree[0, i, 3] == -1 and (u+rw <= left or u >= right)
                and v < lane.stop and v+rh > lane.start and cv.contourArea(contour) > .5*rw*rh):
            detached = True
            break
    kernel = np.ones((3, 3), np.uint8)
    closed = cv.morphologyEx(edges, cv.MORPH_CLOSE, kernel)
    contours, tree = cv.findContours(closed, cv.RETR_TREE, cv.CHAIN_APPROX_SIMPLE)
    rims = []
    for i, contour in enumerate(contours):
        if tree[0, i, 3] >= 0 or tree[0, i, 2] < 0:
            continue
        u, v, rw, rh = cv.boundingRect(contour)
        if not (.8*w <= rw <= 1.4*w and .8*h <= rh <= 2*h and u <= left and u+rw >= right
                and v <= lane.start and v+rh >= lane.stop and abs(start+u+rw/2-x) < w/12
                and abs(origin+v+rh/2-y) < h/5):
            continue
        area = cv.contourArea(contour)
        if (area >= .85*rw*rh and area >= .90*cv.contourArea(cv.convexHull(contour))
                and cv.pointPolygonTest(contour, (x-start, y-origin), False) >= 0):
            rims.append(contour)
    checks["rim"] = len(rims) == 1
    bright = cv.inRange(strip, (125,)*3, (255,)*3)
    u, v, rw, rh = left, lane.start, width, h
    outside = bool(bright[lane, :left].any() or bright[lane, right:].any())
    if checks["rim"]:
        rim = rims[0]
        u, v, rw, rh = cv.boundingRect(rim)
        filled = cv.drawContours(np.zeros_like(bright), rims, 0, 255, cv.FILLED)
        outside = bool(np.any(bright[lane] & ~filled[lane]))
        detached = detached or any(cv.pointPolygonTest(rim, (int(a), int(b)+lane.start), True) >= h/4
                                   for b, a in np.argwhere(bright[lane]) if a < left or a >= right)
        if len(band) == 1:
            r = band[0]
            a, b = r["x"]-start, r["y"]-origin
            c, d = a+r["w"], b+r["h"]
            face = np.zeros_like(edges)
            face[lane, left:right] = 255
            outline = cv.drawContours(np.zeros_like(edges), rims, 0, 255, 1)
            border = outline & edges & ~cv.dilate(face, kernel)
            checks["frame_rim"] = bool(u <= a < c <= u+rw and v <= b < d <= v+rh and border[b:d, a:c].any())
    checks["red"] = not (red[:, :u].any() or red[:, u+rw:].any())
    bounds = start+u, origin+v, start+u+rw, origin+v+rh
    _, labels, stats, _ = cv.connectedComponentsWithStats(bright)
    core = set(np.unique(labels[y-origin-h//3:y-origin+h//3, x-start-30:x-start+30]))
    glyphs = []
    side_height = 0
    for i, (u, v, rw, rh, _) in enumerate(stats[1:], 1):
        if left < u and u+rw < right and lane.start < v and v+rh < lane.stop:
            glyphs.append((start+u, origin+v, start+u+rw, origin+v+rh))
        elif i in core:
            detached = True
        elif (u+rw <= left or u >= right) and lane.start < v and v+rh < lane.stop:
            side_height = max(side_height, rh)
    glyphs.sort()
    if len(glyphs) == 2 and side_height >= min(b-t for _, t, _, b in glyphs):
        detached = True
    checks["wing_outside"] = outside
    checks["wing_detached"] = detached
    checks["wing_far"] = outside or detached
    checks["wings"] = checks["rim"] and not checks["wing_far"]
    checks["glyphs"] = len(glyphs) == 2
    checks["glyph_pair"] = checks["glyphs"] and bool(
        glyphs[0][2] <= glyphs[1][0] and max(g[1] for g in glyphs) < min(g[3] for g in glyphs))
    reason = None
    if not checks["red"] or not checks["glyph_pair"]:
        reason = "button_conflict"
    if checks["red"] and not checks["wings"]:
        reason = "panel_wing"
    rim = rims[0] + np.array((start, origin), dtype=np.int32) if checks["rim"] else None
    return reason, glyphs, bounds, (start+left, top, start+right, top+h, rim)


def panel_command(word):
    token = "".join(c for c in unicode_normalize("NFKC", word) if c.isalnum())
    return bool(BUTTON_CONTROL.fullmatch(token) or token.upper() in (
                "BUY", "SEND", "GO", "STOP", "QUIT", "PAY", "PURCHASE", "DELETE", "RESET",
                "SUBMIT", "CONTINUE", "取消", "次", "送信", "確認")
                or not token and re.search(r"[×✕✖]", word))


def panel_control(word):
    text = unicode_normalize("NFKC", word)
    return (panel_command(text) or any(panel_command(part) for part in re.findall(r"[A-Za-z]+", text))
            or bool(re.search(r"[?@×✕✖]|取消|中止|次|認証|発行", text)))


def frame_button(band, bounds, glyphs, checks, *, literal_rim=False):
    checks["frame_single"] = len(band) == 1
    if not checks["frame_single"]:
        return False
    r = band[0]
    word = unicode_normalize("NFKC", r["text"])
    upper = word.upper()
    letters = "".join(re.findall(r"[A-Za-z]", word))
    marks = [c for c in word if not c.isalnum()]
    l, t, right, bottom = r["x"], r["y"], r["x"]+r["w"], r["y"]+r["h"]
    checks.update(frame_ok=word == "OK", frame_bracket=word in BRACKET_OK,
                  frame_case=upper != word and (upper == "OK" or upper in BRACKET_OK),
                  frame_extra="OK" in upper and upper != "OK" and upper not in BRACKET_OK,
                  frame_ascii=r["text"].isascii(), frame_japanese=bool(re.search(r"[ぁ-ヿ一-鿿]", word)),
                  frame_ordered_ok=letters == "OK", frame_other_letter=any(c not in "OKok" for c in letters),
                  frame_other_text=any(c.isnumeric() or not c.isascii() and c.isalpha() for c in word),
                  frame_other_symbol=any(c not in PANEL_LAYOUT for c in marks),
                  frame_layout=any(c in PANEL_LAYOUT for c in marks),
                  frame_covers=covers_glyphs(glyphs, l, t, right, bottom))
    if not bounds:
        return False
    a, b, c, d = bounds
    checks["frame_button"] = bool(a <= l < right <= c and b <= t < bottom <= d)
    checks["frame_marks"] = not any(c.isalnum() for c in word)
    checks["frame_letters"] = bool(letters)
    checks["frame_numeric_or_jp"] = checks["frame_japanese"] or any(c.isnumeric() for c in word)
    checks["frame_danger"] = panel_control(word)
    plain = upper.strip("-=─━_―·•.。|")
    decoration = bool(word) and all(c in PANEL_MARKS for c in word)
    checks["frame_pair"] = len(letters) == 2
    checks["frame_print"] = bool(letters) and checks["frame_ascii"] and all(c.isalpha() or c in PANEL_MARKS for c in word)
    checks["frame_control"] = checks["frame_danger"]
    known = plain == "OK" or plain in BRACKET_OK or decoration
    fragment = checks["frame_print"] and len(letters) == 1 and (
        letters.upper() in ("O", "K") or checks["frame_layout"] and 0 <= r["confidence"] < .5)
    layout = checks["frame_layout"] and "".join(c for c in word if c not in PANEL_LAYOUT) in ("", "O", "K", "OK")
    checks["frame_opposed"] = checks["frame_control"] or not (known or fragment or layout or literal_rim)
    checks["frame_conflict"] = checks["frame_opposed"] or not (known or checks.get("frame_rim", False))
    return checks["frame_button"] and checks["frame_covers"] and not checks["frame_conflict"]


def panel_text(panel, box, band, glyphs, same_ok, checks):
    x, y, w, h = box
    left, top = x-w//2, y-h//2
    needs_panel = len(band) > 1 or any(
        not (x-30 <= r["x"] < r["x"]+r["w"] <= x+30 and y-15 <= r["y"] < r["y"]+r["h"] <= y+15)
        for r in band)
    checks.update(control=False, strong=False, digit=False, center=False, fragment=False, words=False)
    if panel:
        (a, _, width, _), (p, q, pw, ph) = panel
        checks.update(external=False, crossing=False)
    reason = "panel_missing" if needs_panel and not panel else None
    seen = False
    for r in band:
        word = r["text"]
        l, t, right, bottom = r["x"], r["y"], r["x"]+r["w"], r["y"]+r["h"]
        issue = button_text_issue(r)
        command = panel_control(word) if panel else bool(BUTTON_CONTROL.fullmatch(word.strip("!！。.")))
        control = not same_ok and (command or issue == "row_control" or word == "次")
        checks["control"] |= control
        checks["strong"] |= issue == "row_strong"
        checks["digit"] |= any(c.isnumeric() for c in word)
        checks["center"] |= bool(l < x+30 and x-30 < right and t < y+15 and y-15 < bottom)
        checks["fragment"] |= len(word) == 1 and not issue
        checks["words"] |= len(word) > 1 and word != "OK"
        if same_ok:
            continue
        if word != "OK" and word.upper() == "OK":
            reason = "row_control"
            continue
        if panel and len(band) == 1 and checks["center"]:
            reason = "button_text"
        elif not needs_panel:
            reason = issue
        elif panel:
            if BUTTON_CONTROL.fullmatch(word):
                reason = reason or "panel_control"
            if right <= a or l >= a+width:
                checks["external"] = True
                if control:
                    reason = reason or "panel_control"
                if issue in ("row_strong", "row_digit") or not word.isalpha():
                    reason = reason or "background_conflict"
            elif l < p or t < q or right > p+pw or bottom > q+ph:
                checks["crossing"] = True
                reason = reason or "panel_crossing"
            elif (l < left-1 or right > left+w+1 or t < top-1 or bottom > top+h+1
                  or not any(l < x2 and x1 < right and t < y2 and y1 < bottom for x1, y1, x2, y2 in glyphs)):
                reason = reason or "panel_text"
            elif seen or issue or word != "OK":
                reason = reason or "button_text"
            else:
                seen = True
    checks["text"] = reason is None
    return reason


def completion_risk(words):
    text = "".join(words)
    if DENIED.search(text):
        return "denied"
    if CONFIRM.search(text) or re.search(r"最終確認|よろしい|キャンセル|変更しますか", text):
        return "confirm"
    if re.search(r"失敗|エラー|未完了|待ちください|いいえ|中止|ていません|しません|ではありません", text):
        return "negative"
    if (any(pattern.search(text) for pattern in (CHARGE, CREDENTIALS, SESSION_CONFLICT))
            or re.search(r"認証|発行", text)):
        return "danger"
    if UNSAFE.search(text):
        return unsafe_reason(words, text)
    if re.search(r"[?？]", text):
        isolated = any(s in ("?", "？") for s in words) and len(re.findall(r"[?？]", text)) == 1
        return "isolated_question" if isolated else "confirm"


def row_completions(rows):
    return COMPLETE.findall("".join(r["text"] for r in rows if r["confidence"] >= .5))


def panel_row(r, panel, top):
    p, q, pw, _ = panel[1]
    return q < r["y"]+r["h"] <= top and r["x"] < p+pw and r["x"]+r["w"] > p


def matches_panel(image, inner, nonce, proof):
    x, y, w, h = inner
    pixels = image[y:y+h, x:x+w].tobytes()
    digest = sha256(b"dorapo-panel-v1\0" + nonce.encode("ascii") + b"\0" + pixels)
    return compare_digest(digest.hexdigest(), proof)


def crosses_bottom(image, r, area, bottom, button_bottom):
    x, y, w, h = r["x"], r["y"], r["w"], r["h"]
    edge = bottom-y
    if y < button_bottom or not 0 < 2*edge <= h:
        return False
    bright = cv.inRange(image[y:y+h, x:x+w], (110,)*3, (255,)*3) != 0
    return bool(((area[edge-1] == 2) & (area[edge] == 1) & bright[edge-1] & bright[edge]).any())


def background_conflict(words):
    text = "".join(words)
    return (completion_risk(words) or MENU_UNSAFE.search(text) or SUBMIT.search(text) or panel_control(text)
            or any(panel_control(s) for s in words) or re.search(r"完了|[←→↑↓▶◀<>¥$€£]", text))


def heading_sentence(image, rows, panel, hole, outer, button, rim, top, phrase, checks):
    (_, b, _, _), (p, q, pw, ph) = panel
    mask = np.zeros((1200, 540), np.uint8)
    cv.drawContours(mask, [outer], 0, 1, cv.FILLED)
    cv.drawContours(mask, [hole], 0, 2, cv.FILLED)
    cv.drawContours(mask, [hole], 0, 1, 1)

    def pixels(r):
        return mask[r["y"]:r["y"]+r["h"], r["x"]:r["x"]+r["w"]]

    _, rim_top, _, rim_height = cv.boundingRect(rim)
    limit = min(top, rim_top)

    def placed(r):
        return p <= r["x"] < r["x"]+r["w"] <= p+pw and b <= r["y"] < r["y"]+r["h"] <= limit

    lines, outside, retained, extras = [], [], [], []
    border = []
    for r in rows:
        if r is not button:
            area = pixels(r)
            if (area == 2).any():
                if panel_row(r, panel, top):
                    lines.append(r)
                else:
                    extras.append(r)
            elif area.any():
                if r["text"] and all(c in BUTTON_RIM for c in r["text"]):
                    continue
                border.append(r)
            else:
                outside.append(r["text"])
        retained.append(r)

    lines.sort(key=lambda r: r["y"])
    title = lines[0] if lines and SUCCESS_TITLE.fullmatch(lines[0]["text"]) else None
    inner = lines[1:] if title else lines
    text = "".join(r["text"] for r in inner)
    match = SUCCESS_BODY.fullmatch(text)
    checks.update(heading_body_exact=bool(match),
                  heading_body_confident=bool(inner) and all(r["text"] and .5 <= r["confidence"] <= 1 for r in inner),
                  heading_body_position=bool(inner) and all(placed(r) and (pixels(r) == 2).all() for r in inner)
                  and all(u["y"]+u["h"] <= v["y"] for u, v in zip(lines, lines[1:])),
                  heading_extra_inside=bool(extras))
    failure = None
    if extras:
        checks["tail_single"] = len(extras) == 1
        tail = extras[0]
        checks["tail_below"] = checks["tail_single"] and crosses_bottom(
            image, tail, pixels(tail), q+ph-1, rim_top+rim_height)
        extra = "".join(r["text"] for r in extras)
        checks.update(tail_control=panel_control(extra), tail_submit=bool(SUBMIT.search(extra)),
                      tail_digit=bool(re.search(r"\d", extra)), tail_symbol=bool(re.search(r"[←→↑↓▶◀<>¥$€£]", extra)))
        failure = "panel_text"
        if checks["tail_below"] and checks.get("panel_match") is True:
            local = image[rim_top+rim_height:q+ph-2, p+2:p+pw-2]
            checks["tail_clear"] = bool(local.size) and not recognize(local)
            if checks["tail_digit"]:
                digit = tail.get("_digit_top")
                checks["tail_digit_outside"] = (type(digit) is int and q+ph <= digit < tail["y"]+tail["h"])
            if (checks["tail_clear"] and not background_conflict([extra])
                    and (not checks["tail_digit"] or tail.get("_digit_end", tail["y"]+tail["h"]) > q+ph
                         and (checks["tail_digit_outside"] or checks.get("reference_match") is True))):
                if background_conflict([r["text"] for r in rows if r is tail or not pixels(r).any()]):
                    checks["background_risk"] = True
                    return None, "background_conflict"
                retained = [r for r in retained if r is not tail]
                failure = None
    if len(retained) != len(rows):
        clean_words = [r["text"] for r in retained]
        if completion_risk(clean_words) or MENU_UNSAFE.search("".join(clean_words)) or len(row_completions(retained)) > 1:
            checks["background_join"] = True
            return None, "background_conflict"
    risk = bool(background_conflict(outside))
    border_conflict = bool(border)
    if border and checks.get("panel_match") is True and checks.get("reference_match") is True:
        border_conflict = False
        for include_background in (False, True):
            for include_tail in ((False, True) if extras and not failure else (False,)):
                words = [r["text"] for r in rows if r in border or include_background and not pixels(r).any()
                         or include_tail and r in extras]
                risk |= bool(background_conflict(words))
    if border_conflict or risk:
        checks.update(background_border=border_conflict, background_risk=risk)
        return None, "background_conflict"
    if not title or not .5 <= title["confidence"] <= 1:
        return None, "panel_crossing"
    if not match or phrase and phrase != match[1] or not checks["heading_body_confident"]:
        return None, "no_completion"

    if (not placed(title) or not title["y"] <= q < title["y"]+title["h"]
            or not pixels(title).all() or not (pixels(title) == 2).any()):
        failure = "panel_crossing"
    elif not checks["heading_body_position"]:
        failure = "phrase_position"
    cv.drawContours(mask, [rim], 0, 3, cv.FILLED)
    if not (pixels(button) == 3).all():
        return None, "button_text"
    return (title["text"], text, match[1]), failure


def rim_read(row, glyphs, checks):
    text = row["text"]
    letters = "".join(c for c in text if c.isalpha())
    if (not checks.get("frame_rim") or not checks["frame_button"] or not checks["frame_covers"]
            or row.get("words_complete") is not True or panel_control(text)
            or not all(c in BUTTON_RIM or c.isascii() and c.isalpha() for c in text)
            or not any(c in BUTTON_RIM for c in text) or len(letters) > 2):
        return False
    other = row.get("_other_letter_boxes", ())
    if not other and letters not in ("", "O", "K", "OK"):
        return False
    checks["frame_center_conflict"] = any(
        x < r and x+w > l and y < b and y+h > t for x, y, w, h in other for l, t, r, b in glyphs)
    return not checks["frame_center_conflict"]


def panel_phrase(image, rows, panel, hole, top, phrase):
    p, q, pw, _ = panel[1]
    body = [r for r in rows if panel_row(r, panel, top)]
    if any(not inside(hole, r["x"], r["y"], r["w"], r["h"]) for r in body):
        return None, "panel_crossing"
    found = row_completions(body)
    if len(found) > 1:
        return None, "duplicate_completion"
    if phrase and (not found or phrase != found[0]):
        return None, "panel_missing"
    if found:
        return found[0], None
    local = recognize(image[q+6:top, p+6:p+pw-6])
    words = [r["text"] for r in local]
    if reason := completion_risk(words):
        return None, reason
    if any(panel_control(word) or SUBMIT.fullmatch(word) for word in words):
        return None, "panel_control"
    if any(not (0 <= r["x"] < r["x"]+r["w"] <= 540 and 0 <= r["y"] < r["y"]+r["h"] <= 1200)
           for r in local):
        return None, "panel_crossing"
    found = row_completions(local)
    if len(found) > 1:
        return None, "duplicate_completion"
    if MENU_UNSAFE.search(COMPLETE.sub("", "".join(words))):
        return None, "danger"
    if not found:
        return None, None
    trusted = "".join(r["text"] for r in local if r["confidence"] >= .5)
    if any(r["confidence"] >= .5 and r["text"] not in trusted for r in body):
        return None, "phrase_position"
    return found[0], None


def completed_dialog(image, labels, rows, phrase, probe=None):
    observed = [r for r in rows if 150 <= r["y"] + r["h"] // 2 < 987]
    words = [r["text"] for r in (observed if probe is None else rows)]
    if reason := completion_risk(words):
        return reject(probe, reason)
    if not phrase and any(MENU_UNSAFE.search(word) for word in words):
        return reject(probe, "danger")
    if probe is not None and len(row_completions(rows)) > 1:
        return reject(probe, "duplicate_completion")
    if not phrase and (probe is None or not any(r["text"].strip() for r in observed)):
        return UNKNOWN
    boxes = [(x, y, w, h) for x, y, w, h in red_boxes(image)
             if 51 <= w <= 190 and 18 <= h <= 90 and 422 < y < 987]
    if len(boxes) != 1:
        return reject(probe, "button_count", UNKNOWN) if phrase or boxes else UNKNOWN
    x, y, w, h = boxes[0]
    if not (90 < x < 460 and 60 <= w <= 158 and 30 <= h <= 85):
        return reject(probe, "button_shape", UNKNOWN)
    above = "".join(s for s, _, b in labels if 150 <= b < y - h // 2 and not TITLE.fullmatch(s))
    if phrase and phrase not in above:
        return reject(probe, "phrase_position", UNKNOWN)
    points = [(r["x"] + r["w"] // 2, r["y"] + r["h"] // 2) for r in observed if r["text"] == "OK"]
    if len(points) > 1 or any(abs(x-a) > w//2 or abs(y-b) > h//2 for a, b in points):
        return reject(probe, "other_ok")
    if any(r["text"] != "OK" and SUBMIT.fullmatch(r["text"])
           and not (probe is not None and r["text"].upper() == "OK"
                    and r["y"] < y-h//2+h and r["y"]+r["h"] > y-h//2) for r in observed):
        return reject(probe, "row_control")
    if probe is None:
        band = [r for r in observed if abs(r["y"] + r["h"] // 2 - y) <= h // 2]
        if len(band) > 1 or band and band[0]["text"] != "OK":
            return BLOCKED
    else:
        panels = completion_panels(image, boxes[0])
        heading = probe.get("operator") is OPERATOR_HEADING
        if len(panels) > 1 or not panels and (heading or probe.get("operator") is OPERATOR_RECHECK):
            return reject(probe, "panel_missing")
        panel, hole, outer = panels[0] if panels else ((), None, None)
        top = y - h // 2
        band = [r for r in rows if r["y"] < top + h and r["y"] + r["h"] > top]
        checks = probe["checks"] = {"panel": bool(panel)}
        if heading and "operator_panel" in probe:
            checks["panel_match"] = matches_panel(image, panel[1], *probe["operator_panel"])
            if "operator_reference" in probe:
                checks["reference_match"] = matches_panel(image, panel[1], *probe["operator_reference"])
            if not checks["panel_match"] or not checks.get("reference_match", True):
                return reject(probe, "panel_mismatch")
        if not panel and not phrase:
            if not any(panel_control(word) for word in words) and sum(word.upper() == "OK" for word in words) <= 1:
                probe["missing_phrase"] = True
            return UNKNOWN
        if panel and any((r["y"] >= top+h or r["y"]+r["h"] <= top)
                         and not TITLE.fullmatch(r["text"]) and panel_control(r["text"]) for r in observed):
            checks["frame_control"] = True
            return reject(probe, "panel_control")
        shape, glyphs, bounds, face = panel_button(image, panel, boxes[0], band, checks) if panel else (None, [], (), ())
        literal = False
        if heading and len(band) == 1:
            r = band[0]
            if type(r.get("single_word")) is bool:
                checks["frame_single_word"] = r["single_word"]
            affix = r.get("_button_affix")
            if type(affix) is tuple and len(affix) == 3 and all(type(v) is bool for v in affix):
                checks["frame_affix_p"], checks["frame_affix_s"], checks["frame_affix_other"] = affix
            literal = r.get("_literal_button") is True and (
                literal_button(r["text"]) if checks.get("frame_rim") is True else r["text"] == "OK")
        same_ok = frame_button(band, bounds, glyphs, checks, literal_rim=literal and checks.get("frame_rim") is True)
        issue = panel_text(panel, boxes[0], band, glyphs, same_ok, checks)
        reason = shape or issue
        if reason and (checks["control"] or checks["digit"] or checks.get("frame_danger")):
            return reject(probe, reason)
        if panel:
            ambiguous = (reason == "button_text" and checks.get("frame_rim") and checks["frame_button"]
                         and checks["frame_covers"] and checks["frame_print"])
            if reason in ("panel_crossing", "panel_control") or not heading and not phrase and reason and not ambiguous:
                return reject(probe, reason)
            route = ()
            if heading:
                if shape or not checks.get("frame_button") or not checks.get("frame_covers"):
                    return reject(probe, reason or "button_text")
                confirmed, failure = heading_sentence(image, rows, panel, hole, outer, band[0], face[4], top, phrase, checks)
                if not confirmed or failure in ("panel_crossing", "phrase_position") and not phrase:
                    return reject(probe, failure)
                if (checks.get("panel_match") and not failure and reason in (None, "button_text")
                        and rim_read(band[0], glyphs, checks)):
                    reason = None
                elif not same_ok or not literal:
                    reason = reason or "button_text"
                reason = failure or reason
                title, text, phrase = confirmed
                route = ("heading", title, text)
            else:
                phrase, failure = panel_phrase(image, rows, panel, hole, top, phrase)
                if failure:
                    if failure == "panel_missing":
                        checks["panel"] = False
                    return reject(probe, failure)
            if not phrase:
                probe["missing_phrase"] = True
                return UNKNOWN
            location = check_button_row(image, panel, boxes[0], bounds, glyphs, checks)
            word = check_button_word(image, face, glyphs, checks) if not shape else ()
            if ambiguous and not heading:
                assisted = probe.get("operator") is OPERATOR_RECHECK and checks["frame_layout"]
                checks["crop_conflict"] = not (location and word and (
                    assisted or reads_inside(band[0], face, location, word)))
                if not checks["crop_conflict"]:
                    reason = None
                    checks["text"] = True
            if reason or not location or not word:
                return reject(probe, reason or ("band_conflict" if not location else "button_read"))
            return Page("complete", (x, y), completion=phrase, completion_box=boxes[0],
                        completion_panel=(*panel, bounds, tuple(glyphs), location, word, *route))
    button = image[y-15:y+15, x-30:x+30]
    ink = 255 - cv.inRange(button, (115,)*3, (255,)*3)
    first = line(ink, "eng", scale=6)
    if probe is not None:
        gray = cv.cvtColor(button, cv.COLOR_BGR2GRAY)
        contrast = cv.threshold(gray, 0, 255, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)[1]
        second = line(contrast, "eng", scale=6)
        checks.update(crop1=first == "OK", crop2=second == "OK")
        if reason:
            return reject(probe, reason)
        if second != first:
            return reject(probe, "crop_disagree")
    if first != "OK":
        return reject(probe, "crop_non_ok", UNKNOWN)
    return Page("complete", (x, y), completion=phrase, completion_box=boxes[0] if probe is not None else ())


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
