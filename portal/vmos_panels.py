from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from hashlib import sha256
from hmac import compare_digest
import json
from pathlib import Path
import re
import subprocess

import cv2 as cv
import numpy as np

from drapo.registration import clean, recognize as login_rows
from drapo.stamina import recognize
from .menus import CHARGE, SESSION_CONFLICT, UNSAFE, normalize, protected_game
from .transfer_screen import line, rectangles
from .vmos_hud import left_stp, left_stp_rows, parse_balance

BOXES = {
    "home": ((20, 950, 146, 39), (198, 939, 140, 46), (190, 1130, 66, 33)),
    "everyone": ((125, 288, 267, 40), (108, 421, 305, 39), (53, 557, 412, 43)),
    "areas": ((280, 118, 176, 51), (51, 209, 158, 35), (67, 670, 127, 25)),
    "beginner": ((270, 1026, 103, 21), (270, 1048, 82, 25)),
    "stage": ((270, 201, 111, 48), (273, 273, 154, 22), (273, 273, 33, 22),
              (334, 321, 143, 24), (368, 322, 14, 21)),
    "depart": ((178, 164, 183, 28), (356, 651, 108, 52), (207, 206, 126, 26), (222, 655, 102, 48)),
    "depart_414": ((178, 156, 183, 28), (356, 643, 108, 52), (207, 198, 126, 26),
                   (222, 647, 102, 48), (85, 645, 103, 49), (154, 478, 138, 22)),
    "clear": ((61, 422, 419, 44), (174, 422, 163, 44)),
    "results": ((34, 156, 99, 22), (165, 1100, 208, 47), (266, 529, 138, 24)),
    "title": ((272, 670, 189, 24), (86, 580, 327, 84)),
    "bonus": ((305, 715, 184, 31), (44, 140, 449, 47), (160, 215, 143, 31)),
    "reward": ((73, 418, 390, 61), (155, 516, 206, 92), (155, 618, 201, 90), (149, 759, 235, 83)),
    "reward_ack": ((55, 490, 430, 75), (194, 565, 152, 58)),
    "ticket": ((80, 515, 379, 25), (90, 461, 345, 48), (155, 565, 241, 86),
               (251, 622, 47, 26), (150, 708, 231, 83)),
    "notice": ((118, 391, 291, 111), (120, 668, 277, 129), (473, 353, 42, 41)),
    "login_info": ((88, 501, 357, 61), (88, 583, 357, 70), (88, 655, 357, 83), (423, 459, 42, 41)),
    "reminder": ((180, 520, 178, 23), (138, 559, 267, 88), (219, 656, 108, 51)),
    "milestone": ((225, 520, 90, 25), (152, 570, 235, 65), (220, 657, 104, 49)),
}
_DOWNLOAD_CONTROLS = ((208, 438, 133, 23), (127, 624, 111, 48), (299, 622, 103, 49))
_DOWNLOAD_LINES = ((134, 484, 270, 25), (134, 509, 270, 23), (134, 532, 270, 29))
BUTTONS = {"title": (250, 622), "download": None, "bonus": (397, 730), "reward": (266, 800),
           "reward_ack": (270, 590), "ticket": (265, 749), "notice": (494, 373),
           "login_info": (444, 479), "reminder": (273, 681), "milestone": (272, 682)}
LOGIN_TEMPLATES = ("bonus", "reward", "ticket", "notice")
TICKET_ANCHORS = (0, 1, 4)
LOGIN_PROMPTS = (*LOGIN_TEMPLATES, "reward_ack", "login_info")
LOGIN_PROBES = frozenset((*LOGIN_PROMPTS, "identity", "protected", "ambiguous", "unknown", "calendar", "tap_wait",
                          "repeat", "stale", "ack", "timeout", "home", "keyboard", "transfer_title", "fields",
                          "other_screen", "credentials", "session", "spend", "account", "at_mark", "choice",
                          "currency", "draw", "ocr_error", "calendar_mismatch"))
LOGIN_CHECKS = frozenset(("header", "bonus_template", "day", "day_template", "gift", "tap_exact", "tap_crop",
                          "at_single", "at_isolated", "at_hud", "at_body", "at_word", "at_day", "at_gift",
                          "at_tap", "at_template", "at_other", "at_flat", "crop_login", "crop_day",
                          "crop_bonus", "crop_gift", "crop_match", "crop_risk", "calendar_match",
                          "at_name", "at_icon", "role_match", "at_fixed", "at_complete", "at_contact",
                          "at_row_contact", "at_region_mark", "at_region_contact", "at_region_complete",
                          "at_bounded", "at_region_bounded", "at_aligned", "at_separated", "at_region_clear",
                          "at_full_missing", "at_full_near", "at_full_separated", "at_region_separated",
                          "at_region_isolated", "at_region_missing", "at_region_near",
                          "at_role_field", "at_stat_field", "at_stat_read", "at_hud_reference", "at_hud_match",
                          "at_upper", "at_profile", "at_gauge", "at_balance", "at_cross_field",
                          "gauge_match", "gauge_stp", "tap_seen", "tap_pair", "tap_frame_expired",
                          "tap_gap_expired", "tap_pair_over_8s", "claim_panel", "claim_title", "claim_exact",
                          "claim_reference", "gift_notice", "info_layout", "info_content", "info_control",
                          "info_outside"))


def crop(im, box):
    x, y, w, h = box
    return im[y:y+h, x:x+w]


def feature(region):
    gray = cv.cvtColor(region, cv.COLOR_BGR2GRAY)
    small = cv.resize(gray, (17, 9), interpolation=cv.INTER_AREA).astype(np.int16)
    edge = np.concatenate((np.diff(small, axis=1)[:-1], np.diff(small, axis=0)[:, :-1]))
    bits = np.packbits(np.stack((edge > 7, edge < -7))).tobytes().hex()
    return [*map(round, cv.mean(region)[:3]), round(gray.std()), bits]


@lru_cache(maxsize=1)
def patterns():
    return json.loads((Path(__file__).resolve().parents[1] / "model/vmos_labels.json").read_text())


def same(a, b):
    return (max(abs(a[i] - b[i]) for i in range(4)) < 13 and
            (int(a[4], 16) ^ int(b[4], 16)).bit_count() <= 34)


def _download_heading(im):
    window = crop(im, (212, 424, 116, 51))
    return cv.boundingRect(cv.inRange(window, (221,)*3, (255,)*3))


def _ink_profile(region, threshold):
    mask = cv.inRange(region, (threshold,)*3, (255,)*3)
    return np.concatenate([np.count_nonzero(mask, axis=axis) for axis in (0, 1)])


def _ink_matches(region, threshold, expected):
    total = sum(expected)
    profile = _ink_profile(region, threshold)
    return total > 0 and len(profile) == len(expected) and 100 * int(np.abs(profile - expected).sum()) <= total


def download_reference(im):
    return dict(heading=_download_heading(im),
                controls=[feature(crop(im, box)) for box in _DOWNLOAD_CONTROLS],
                text=[_ink_profile(crop(im, box), 221 if i < 3 else 251).tolist()
                      for i, box in enumerate(_DOWNLOAD_CONTROLS + _DOWNLOAD_LINES)])


def download_point(im):
    if im.shape != (1200, 540, 3) or im.dtype != np.uint8:
        return None
    ref = patterns()["download"]
    x, y, width, height = _download_heading(im)
    left, top, w, h = ref["heading"]
    dx, dy = x - left, y - top
    if (width, height) != (w, h) or abs(dx) > 16 or abs(dy) > 16:
        return None
    for i, (x, y, w, h) in enumerate(_DOWNLOAD_CONTROLS + _DOWNLOAD_LINES):
        region = crop(im, (x + dx, y + dy, w, h))
        if i < 3 and not same(feature(region), ref["controls"][i]):
            return None
        if not _ink_matches(region, 221 if i < 3 else 251, ref["text"][i]):
            return None
    x, y, w, h = _DOWNLOAD_CONTROLS[-1]
    return x + w // 2 + dx, y + (h + 1) // 2 + dy


def caption_bands(frame):
    for x, y, width, height, angle, slant in ((270, 448, 444, 50, 0, .16), (264, 524, 472, 88, -17, .48)):
        matrix = cv.getRotationMatrix2D((x, y), angle, 1.)
        matrix[:, 2] -= (x, y)
        matrix[0] += slant * matrix[1]
        matrix[:, 2] += (width // 2, height // 2)
        yield cv.warpAffine(frame, matrix, (width, height), flags=cv.INTER_CUBIC)


def caption_candidate(image, *, bands=None):
    if bands is None:
        bands = caption_bands(cv.cvtColor(image, cv.COLOR_BGR2GRAY))
    for band in bands:
        light = band > 176
        dark = band < 92
        columns = (light.mean(axis=0) > .13) & (dark.mean(axis=0) > .16)
        coverage = columns.mean()
        if coverage < .48 or dark.mean() < .30 or not .12 < light.mean() < .60:
            continue
        if min(part.mean() for part in np.split(columns, 4)) < .18:
            continue
        yield coverage + light.mean() - light[[0, -1]].mean(), band


def caption_views(band, *, strict=False, exact=False):
    from drapo.linux_ocr import single_line
    from drapo.registration import clean

    def read(view):
        line = single_line(view, strict=True) if strict else single_line(view)
        if not line or not .5 <= line[1] <= 1:
            return "unknown"
        text = clean(line[0]).upper().rstrip("!")
        if text in ("DUNGEONCLEAR", "QUESTCLEAR"):
            return text if exact else "clear"
        return "defeat" if text == "GAMEOVER" else "unknown"

    gray = cv.bitwise_not(band)
    contrast = cv.threshold(gray, 0, 255, cv.THRESH_BINARY | cv.THRESH_OTSU)[1]
    return read(gray), read(contrast)


def caption_match(a, b):
    if a == b == "defeat":
        return "defeat", True
    if a in ("DUNGEONCLEAR", "QUESTCLEAR") and b in ("DUNGEONCLEAR", "QUESTCLEAR"):
        return "clear", a == b
    return "unknown", False


def unopposed_caption(image, band, status, *, word=None):
    flat, angled = caption_bands(cv.cvtColor(image, cv.COLOR_BGR2GRAY))
    source, other = (flat, angled) if status == "clear" else (angled, flat)
    if not np.array_equal(band, source):
        return False
    if word is not None:
        return all(view in ("unknown", word) for view in caption_views(other, strict=True, exact=True))
    a, b = caption_views(other, strict=True)
    return a in ("unknown", status) and b in ("unknown", status)


def qualified_caption(image, band, status, safety):
    if safety != "safe" and not (safety == "hud_unreadable" and status == "clear"):
        return False
    if caption_match(*caption_views(band, strict=True, exact=True)) != (status, True):
        return False
    if unopposed_caption(image, band, status) is not True:
        return False
    return caption_hud(image, safety)


def caption_hud(image, safety):
    if safety == "safe":
        return True
    if safety != "hud_unreadable":
        return False
    return _strong_caption_hud(image)


def _strong_caption_hud(image):
    from drapo.skills import SkillReader
    from drapo.stream_menu import ScreenObserver

    return ScreenObserver.strong_hud(SkillReader().battle_indicators, image)


def paired_caption(image, band, image2, band2, *, first_risk=None, rejection=None):
    from .diagnostic_image import paired_veto

    if rejection is not None:
        for key in ("block", "resource_check", "hud_status", "independent_clear"):
            rejection.pop(key, None)
    if image is image2:
        return "unknown"
    word = None
    try:
        for frame, region in ((image, band), (image2, band2)):
            if (not isinstance(frame, np.ndarray) or frame.shape != (1200, 540, 3) or frame.dtype != np.uint8
                    or not isinstance(region, np.ndarray) or region.ndim != 2 or region.dtype != np.uint8):
                return "unknown"
            a, b = caption_views(region, strict=True, exact=True)
            status, matched = caption_match(a, b)
            if not matched:
                if a == b == "unknown":
                    return "unknown"
                return "words" if "unknown" in (a, b) else "conflict"
            if word is not None and word != a:
                return "conflict"
            word = a
            if unopposed_caption(frame, region, status, word=word) is not True:
                return "direction"
            if _strong_caption_hud(frame) is not True:
                return "hud"
        return paired_veto(image, image2, word, first_risk, rejection, hud_status=status) or status
    except (OSError, ValueError, cv.error, subprocess.SubprocessError):
        return "unknown"


def seen(im, name):
    if im.shape != (1200, 540, 3):
        return False
    if name == "download":
        return download_point(im) is not None
    if name == "reward_ack":
        ref = patterns()[name]
        message = crop(im, BOXES[name][0])
        return (compare_digest(_gift_control(im), ref["control"])
                and same(feature(message), ref["visual"]) and _ink_matches(message, 220, ref["ink"]))
    boxes, expected = BOXES[name], patterns()[name]
    if not boxes or len(boxes) != len(expected):
        return False
    for box, ref in zip(boxes, expected):
        if same(feature(crop(im, box)), ref):
            continue
        if name == "areas" and box == boxes[1] and same(feature(crop(im, (55, 209, 158, 35))), ref):
            continue
        return False
    return True


def name_strip(image):
    return normalize(image)[43:63, 18:126]


def ticket_layout(image):
    if image.shape != (1200, 540, 3):
        return False
    return all(same(feature(crop(image, BOXES["ticket"][i])), patterns()["ticket"][i]) for i in TICKET_ANCHORS)


def info_layout(image):
    if image.shape != (1200, 540, 3):
        return False
    gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    for band, offset, start, stop in ((gray, 480, 130, 410), (gray, 756, 130, 410),
                                      (gray.T, 73, 514, 687), (gray.T, 461, 514, 687)):
        delta = band[offset, start:stop].astype(np.int16) - band[offset-1, start:stop]
        if np.count_nonzero(np.abs(delta) > 25) * 20 < 19 * len(delta):
            return False
    return same(feature(crop(image, BOXES["login_info"][-1])), patterns()["notice"][-1])


def login_identity_changed(image, identity):
    tag = cv.cvtColor(name_strip(image), cv.COLOR_BGR2GRAY)
    return (tag > 160).sum() >= 45 and tag.std() >= 22 and not identity.matches(tag)


def _login_tap_visible(image, *, calendar=False):
    region = crop(image, BOXES["bonus"][0] if calendar else (288, 680, 234, 79))
    gray = cv.cvtColor(region, cv.COLOR_BGR2GRAY)
    if re.fullmatch(r"TAP!?SCREEN!?", line(255-gray if calendar else gray, "eng"), re.I):
        return True
    if calendar:
        _, ink = cv.threshold(gray, 0, 255, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    else:
        ink = 255-cv.inRange(region, (145,)*3, (255,)*3)
    return bool(re.fullmatch(r"TAP!?SCREEN!?", line(ink, "eng"), re.I))


def _login_risk(rows, text, panel):
    risks = set()
    if protected_game(rows):
        risks.add("credentials")
    if SESSION_CONFLICT.search(text):
        risks.add("session")
    for m in UNSAFE.finditer(text):
        word = m.group()
        if word == "@":
            risks.add("at_mark")
        elif CHARGE.fullmatch(word) or word == "チャージ":
            risks.add("spend")
        elif word == "ガチャを":
            risks.add("draw")
        else:
            risks.add("account")
    if re.search(r"消費|有償", text) or "購入" in panel:
        risks.add("spend")
    if re.search(r"[¥$]", text):
        risks.add("currency")
    if re.search(r"選択|選ぶ|交換|同意|承認|規約|入力|ダウンロード|よろしい|キャンセル|いいえ", text):
        risks.add("choice")
    if re.search(r"ガチャ|抽選|引く", panel):
        risks.add("draw")
    if re.search(r"使用する|決定|はい", panel):
        risks.add("choice")
    return risks.pop() if len(risks) == 1 else "protected" if risks else None


def _login_mark(image, mark, checks):
    x, y, w, h = (mark[k] for k in ("x", "y", "w", "h"))
    checks.update(at_isolated=clean(mark["text"]) == "@", at_hud=y+h <= 100, at_body=100 <= y < y+h <= 1050)
    checks["at_word"] = (checks["at_isolated"] and mark.get("single_word") is True
                         and mark.get("words_complete") is True and mark.get("coin_mark_box") == (x, y, w, h))
    if not checks["at_word"]:
        return
    regions = {"at_day": (30, 398, 480, 201), "at_gift": (30, 592, 480, 95),
               "at_tap": (288, 680, 234, 79), "at_template": BOXES["bonus"][2]}
    for key, (left, top, width, height) in regions.items():
        checks[key] = left <= x < x+w <= left+width and top <= y < y+h <= top+height
    checks["at_other"] = not any(checks[k] for k in regions)
    if 0 < x < x+w < 540 and 0 < y < y+h < 1200:
        patch = image[y-1:y+h+1, x-1:x+w+1]
        checks["at_flat"] = bool((patch == patch[0, 0]).all())


def _login_calendar(image, checks):
    rows = login_rows(crop(image, (30, 398, 480, 284)))
    ordered = sorted(rows, key=lambda r: (r["y"], r["x"]))
    risks = set()
    for source in (rows, ordered):
        text = "".join(clean(r["text"]) for r in source)
        if risk := _login_risk(source, text, text):
            risks.add(risk)
    clear = [r for r in ordered if r["confidence"] >= .5]
    upper = "".join(clean(r["text"]) for r in clear if (r["y"]+r["h"])*284 <= 201*1200)
    lower = "".join(clean(r["text"]) for r in clear if r["y"]*284 >= 194*1200)
    checks.update(crop_login="ログイン" in upper, crop_day=bool(re.search(r"[0-9]+日目", upper)),
                  crop_bonus="ボーナス" in lower, crop_gift="プレゼント" in lower, crop_risk=bool(risks))
    checks["crop_match"] = bool(checks["crop_login"] and checks["crop_day"]
                                and re.search(r"ボーナス.{0,9}プレゼント", lower))
    return risks.pop() if len(risks) == 1 else "protected" if risks else None


_CALENDAR_HUD = ((0, 0, 108, 40), (144, 0, 396, 40), (0, 40, 540, 60))
_GAUGE_HUD = (_CALENDAR_HUD[0], (144, 0, 22, 40), _CALENDAR_HUD[2])
_CONTACT = re.compile(r"[A-Za-z0-9.+_%-]@[A-Za-z0-9.-]|[\w.+%-]+@[\w.-]+\.\w+")


def calendar_digest(image, nonce, *, gauges=False):
    domain = b"dorapo-calendar-v4-gauge\0" if gauges else b"dorapo-calendar-v2\0"
    digest = sha256(domain + nonce.encode("ascii") + b"\0")
    digest.update(image[114:680, 25:515].tobytes())
    for box in (_GAUGE_HUD if gauges else _CALENDAR_HUD):
        digest.update(crop(image, box).tobytes())
    return digest.hexdigest()


def _calendar_rows(image, receipt, identity, checks):
    nonce, proof = receipt
    checks["gauge_match"] = compare_digest(calendar_digest(image, nonce, gauges=True), proof)
    checks["calendar_match"] = checks["gauge_match"] or compare_digest(calendar_digest(image, nonce), proof)
    checks["role_match"] = bool(identity and identity.owns(image))
    if not checks["role_match"] or not checks["calendar_match"] or not checks["day_template"]:
        return None, None
    checks["tap_crop"] = _login_tap_visible(image, calendar=True)
    if not checks["tap_crop"]:
        return [], None
    with ThreadPoolExecutor(max_workers=1) as pool:
        local = pool.submit(_login_calendar, image, checks)
        rows = login_rows(image, mark_words=True, calendar_bounds=True)
        return rows, local.result()


def _calendar_mark(mark, text, checks):
    from .diagnostic_image import _observed_slot

    x, y, w, h = (mark[k] for k in ("x", "y", "w", "h"))
    checks["at_icon"] = _observed_slot(clean(mark["text"]), mark) == "coin_icon"
    checks["at_name"] = (mark.get("words_complete") is True and 18 <= x < x+w <= 126 and 43 <= y < y+h <= 63)
    checks["at_complete"] = mark.get("words_complete") is True
    checks["at_fixed"] = (all(type(n) is int for n in (x, y, w, h)) and 0 <= x < x+w <= 540 and 0 <= y < y+h <= 100
                          and (y >= 40 or x+w <= 108 or x >= 144))
    checks["at_contact"] = bool(_CONTACT.search(text))
    return not checks["gauge_match"] and checks["at_complete"] and checks["at_fixed"] and not checks["at_contact"]


def _calendar_bounds(row, key, area=(0, 0, 540, 1200)):
    raw = row.get(key)
    if not isinstance(raw, tuple) or len(raw) != 6 or any(type(n) is not int for n in raw):
        return None
    x, y, r, b, w, h = raw
    if not (0 <= x < r <= w and 0 <= y < b <= h):
        return None
    left, top, width, height = area
    return (left+x*width//w, top+y*height//h,
            left+(r*width+w-1)//w, top+(b*height+h-1)//h)


def _separate_rows(rows, mark, box, checks, prefix, area=(0, 0, 540, 1200)):
    token = clean(mark["text"])
    if token == "@":
        return False
    x, y, r, b = box
    missing = near = False
    for other in rows:
        if other is mark:
            continue
        part = clean(other["text"])
        on_right, on_left = _CONTACT.search(token+part), _CONTACT.search(part+token)
        if not (on_right or on_left):
            continue
        ordered = _calendar_bounds(other, "_row_raw", area)
        extent = ordered or _calendar_bounds(other, "_extent_raw", area)
        if not extent:
            missing = True
            continue
        l2, t2, r2, b2 = extent
        height = max(b-y, b2-t2)
        if max(t2-b, y-b2) >= height or max(l2-r, x-r2) >= 2*height:
            continue
        if ordered and 2*y <= t2+b2 < 2*b and 2*t2 <= y+b < 2*b2:
            if (r <= l2 and not on_right) or (r2 <= x and not on_left):
                continue
        near = True
    checks[prefix+"_missing"] = missing
    checks[prefix+"_near"] = near
    return not (missing or near)


def _clear_hud(rows):
    text = "".join(clean(r["text"]) for r in rows)
    scrubbed = [dict(r, text=clean(r["text"]).replace("@", "")) for r in rows]
    plain = text.replace("@", "")
    return (_login_risk(rows, text, text) == "at_mark" and not _CONTACT.search(text)
            and _login_risk(scrubbed, plain, plain) is None)


def _same_hud_field(a, b):
    from .targets import _detail, _same_strokes

    return bool(a.shape == b.shape and min(a.shape) >= 4 and min(a.std(), b.std()) >= 12
                and cv.matchTemplate(a, b, cv.TM_CCOEFF_NORMED)[0, 0] >= .94
                and _same_strokes(b, _detail(a), None))


def _known_calendar_field(image, word, second, identity, checks):
    from .vmos_hud import _read, evidence_balance, read_stats

    x, y, r, b = min(word[0], second[0]), min(word[1], second[1]), max(word[2], second[2]), max(word[3], second[3])

    def inside(left, top, right, bottom):
        return left <= x < r <= right and top <= y < b <= bottom

    if checks.get("gauge_match") is True:
        checks["at_gauge"] = inside(137, 40, 446, 100)
        if not checks["at_gauge"]:
            return False
        checks["gauge_stp"] = evidence_balance(image, read_stats(image)) is not None
        return checks["gauge_stp"]
    hud = cv.cvtColor(image[:100], cv.COLOR_BGR2GRAY)
    checks["at_role_field"] = inside(18, 43, 126, 63)
    if checks["at_role_field"] and _same_hud_field(identity.label, hud[43:63, 18:126]):
        return _same_hud_field(identity.label[y-43:b-43, x-18:r-18], hud[y:b, x:r])
    stat = None
    if inside(38, 63, 126, 80):
        stat = "level" in read_stats(image)
    elif inside(38, 79, 136, 98):
        stat = "bag" in read_stats(image)
    elif inside(182, 82, 294, 97):
        stat = evidence_balance(image, {}) is not None
    elif inside(447, 63, 534, 80):
        stat = bool(re.fullmatch(r"0|[1-9][0-9]{0,7}", _read(image[63:80, 447:534])))
    checks["at_stat_field"] = stat is not None
    if stat is not None:
        checks["at_stat_read"] = stat
    cells = (("at_upper", 0, 0, 108, 40), ("at_upper", 144, 0, 540, 40),
             ("at_profile", 0, 40, 137, 100), ("at_gauge", 137, 40, 446, 100), ("at_balance", 446, 40, 540, 100))
    for key, left, top, right, bottom in cells:
        if not inside(left, top, right, bottom):
            continue
        checks[key] = True
        return False
    checks["at_cross_field"] = True
    return False


def _calendar_region(image, rows, mark, checks, identity):
    checks["at_row_contact"] = bool(_CONTACT.search(clean(mark["text"])))
    x, y, w, h = (mark[k] for k in ("x", "y", "w", "h"))
    if checks["gauge_match"] and y < 40:
        return False
    for area in _CALENDAR_HUD:
        left, top, width, height = area
        if not (left <= x and x+w <= left+width and top <= y and y+h <= top+height):
            continue
        bounds = _calendar_bounds(mark, "_row_raw")
        word = _calendar_bounds(mark, "_at_raw")
        checks["at_bounded"] = bool(bounds and word and left <= bounds[0] <= word[0] < word[2] <= bounds[2] <= left+width
                                    and top <= bounds[1] <= word[1] < word[3] <= bounds[3] <= top+height)
        if checks["at_bounded"]:
            checks["at_full_separated"] = _separate_rows(rows, mark, bounds, checks, "at_full")
        try:
            region = login_rows(crop(image, area), mark_words=True, calendar_bounds=True)
        except Exception:
            return False
        text = "".join(clean(r["text"]) for r in region)
        if not text:
            return False
        checks.update(at_region_mark="@" in text, at_region_contact=bool(_CONTACT.search(text)))
        if all(type(r.get("words_complete")) is bool for r in region):
            checks["at_region_complete"] = all(r["words_complete"] for r in region)
        checks["at_region_bounded"] = all(_calendar_bounds(r, "_row_raw", area) for r in region)
        if text.count("@") != 1 or not checks["at_region_bounded"]:
            return False
        other = next(r for r in region if "@" in clean(r["text"]))
        second = _calendar_bounds(other, "_at_raw", area)
        region_box = _calendar_bounds(other, "_row_raw", area)
        checks["at_aligned"] = bool(word and second and all(
            region_box[i] <= second[i] < second[i+2] <= region_box[i+2]
            and a[i]*2 <= b[i]+b[i+2] < a[i+2]*2 for a, b in ((word, second), (second, word)) for i in (0, 1)))
        checks["at_region_isolated"] = clean(other["text"]) == "@"
        checks["at_region_separated"] = _separate_rows(region, other, region_box, checks, "at_region", area)
        checks["at_separated"] = checks.get("at_full_separated") is True and checks["at_region_separated"]
        ordered = sorted(region, key=lambda r: (r["_row_raw"][1], r["_row_raw"][0]))
        checks["at_region_clear"] = _clear_hud(region) and _clear_hud(ordered)
        if (not checks["at_bounded"] or not checks["at_aligned"]
                or not (checks["gauge_match"] or checks["at_contact"])
                or checks["at_row_contact"] or checks["at_region_contact"] or not checks["at_region_clear"]
                or checks.get("at_full_missing") is not False or checks.get("at_region_missing") is not False):
            return False
        if checks["at_separated"] and not checks["gauge_match"]:
            return True
        return _known_calendar_field(image, word, second, identity, checks)
    return False


_REWARD_CONTROL = "44757a9f3835fdd6c202477a1ecbeafe6bd1d7f7d301a8034dbc067e2632a915"
_TICKET_CONTROL = "638139ceba27e839f2442fc15bbf775ff1550571d1b7719edca62a435a115345"
_INFO_CONTROL = "05e5a83639fbd57d702e4ca86cdd186a9e1e81b6c4cf14fd07301a468e8bb655"


def _info_control(image):
    button = crop(image, BOXES["login_info"][-1])
    return sha256(cv.inRange(button, (145,)*3, (255,)*3).tobytes()).hexdigest()


def _ticket_control(image):
    button = crop(image, BOXES["ticket"][-1])
    return sha256(cv.inRange(button, (180,)*3, (255,)*3).tobytes()).hexdigest()


def _gift_control(image):
    button = crop(image, BOXES["reward_ack"][1])
    return sha256(cv.inRange(button, (220,)*3, (255,)*3).tobytes()).hexdigest()


def _reward_control(image):
    digest = sha256(b"dorapo-login-reward-v1-ink180")
    for box in (BOXES["reward"][0], BOXES["reward"][-1]):
        mask = cv.inRange(crop(image, box), (180,)*3, (255,)*3)
        digest.update(mask.tobytes())
    return digest.hexdigest()


def _claim_prompt(image, kind, panel, checks, after_bonus, *, variant=False):
    checks["claim_panel"] = bool(panel)
    reference = kind == "reward" and after_bonus and compare_digest(_reward_control(image), _REWARD_CONTROL)
    if variant and kind == "ticket" and after_bonus:
        reference = compare_digest(_ticket_control(image), _TICKET_CONTROL)
    checks["claim_reference"] = reference
    if not panel and not reference and (kind != "reward" or not after_bonus):
        return "unknown"
    button = crop(image, BOXES[kind][-1])
    sources = [255-cv.cvtColor(button, cv.COLOR_BGR2GRAY), 255-cv.inRange(button, (190,)*3, (255,)*3)]
    if kind == "reward" and (not panel or reference):
        sources.append(255-cv.cvtColor(crop(image, BOXES[kind][0]), cv.COLOR_BGR2GRAY))
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        reads = list(pool.map(lambda part: line(part, "jpn"), sources))
    claim = r"受け取る!*" if variant else r"受け?取[るり]!*"
    checks["claim_exact"] = any(re.fullmatch(claim, text) for text in reads[:2])
    if len(reads) == 3:
        checks["claim_title"] = bool(re.fullmatch("ログインボーナス!*", reads[-1]))
    for text in reads:
        risk = _login_risk([{"text": text}], text, text)
        if risk:
            return risk
        if re.search(r"円|有料|支払|条件|必要|不可|できな|受け?取[られ]|しない|中止|戻る|閉じる|やめる|あとで|後で", text):
            return "protected"
    return kind if reference or checks["claim_exact"] and (panel or checks["claim_title"]) else "unknown"


def login_prompt(image, *, home=False, checks=None, receipt=None, identity=None, after_bonus=False, after_reward=False):
    if checks is None:
        checks = {}
    else:
        checks.clear()
    if rectangles(image):
        return "fields"
    if any(seen(image, k) for k in ("title", "download", "depart", "depart_414")):
        return "other_screen"
    anchor = same(feature(crop(image, BOXES["bonus"][2])), patterns()["bonus"][2])
    local_risk = None
    if receipt is not None:
        checks["day_template"] = bool(anchor)
        rows, local_risk = _calendar_rows(image, receipt, identity, checks)
        if not checks["role_match"]:
            return "identity"
        if rows is None:
            return "calendar_mismatch"
        if not checks["tap_crop"]:
            return "tap_wait"
        if not rows:
            return "unknown"
    else:
        rows = login_rows(image, mark_words=True)
    text = "".join(clean(r["text"]) for r in rows)
    panel = "".join(clean(r["text"]) for r in rows if 100 <= r["y"] < 1050)
    hits = [k for k in LOGIN_TEMPLATES if seen(image, k)]
    variant = receipt is None and "ticket" not in hits and ticket_layout(image)
    if variant:
        hits.append("ticket")
    gift_notice = seen(image, "reward_ack")
    info = info_layout(image)
    if info:
        checks.update(info_layout=True, info_content=seen(image, "login_info"),
                      info_control=compare_digest(_info_control(image), _INFO_CONTROL),
                      info_outside=any(r["y"] > 756 and CHARGE.search(clean(r["text"])) for r in rows))
    if gift_notice or after_reward:
        checks["gift_notice"] = gift_notice
    clear = [r for r in rows if 100 <= r["y"] < 680 and r["confidence"] >= .5]
    days = [r for r in clear if re.search(r"[0-9]+日目", clean(r["text"]))]
    split = any("ログイン" in clean(day["text"]) and day["y"]+day["h"] <= gift["y"]
                and re.search(r"ボーナス.{0,9}プレゼント", clean(gift["text"])) for day in days for gift in clear)
    header = split or any("ログインボーナス" in clean(r["text"]) for r in clear)
    calendar = bool(days) or anchor
    taps = [r for r in rows if re.fullmatch(r"TAP!?SCREEN!?", clean(r["text"]), re.I)]
    misplaced = any(not (288 <= r["x"]+r["w"]/2 < 522 and 680 <= r["y"]+r["h"]/2 < 759) for r in taps)
    gift = bool(re.search(r"プレゼント|獲得|報酬|無料|配布|受け取", panel))
    checks.update(header=header, bonus_template="bonus" in hits, day=bool(days), day_template=bool(anchor),
                  gift=gift, tap_exact=len(taps) == 1 and not misplaced and taps[0]["confidence"] >= .5,
                  at_single=text.count("@") == 1)
    if checks["at_single"]:
        mark = next(r for r in rows if "@" in clean(r["text"]))
        _login_mark(image, mark, checks)
    if anchor and receipt is None:
        local_risk = _login_calendar(image, checks)
        if not checks["tap_exact"]:
            checks["tap_crop"] = _login_tap_visible(image)
    if (receipt is not None or header and calendar or anchor and checks["crop_match"]) and "bonus" not in hits:
        hits.append("bonus")
    risk = _login_risk(rows, text, panel if len(hits) == 1 or gift_notice or variant or info else "")
    if receipt is not None and checks["at_single"]:
        valid = _calendar_mark(mark, text, checks)
        if not valid and checks["at_fixed"] and risk == "at_mark":
            valid = _calendar_region(image, rows, mark, checks, identity)
        if valid and risk == "at_mark":
            scrubbed = [dict(r, text=clean(r["text"]).replace("@", "")) for r in rows]
            risk = _login_risk(scrubbed, text.replace("@", ""), panel)
    if local_risk or risk:
        return "protected" if local_risk and risk and risk != local_risk else risk or local_risk
    if info:
        if (not checks["info_content"] or not checks["info_control"] or hits or calendar or taps or gift_notice
                or receipt is not None or seen(image, "reminder") or seen(image, "milestone")):
            return "ambiguous"
        crosses = [r for r in rows if re.fullmatch(r"[×xX✕✖╳]", clean(r["text"]))]
        if len(crosses) > 1 or any(not (423 <= r["x"]+r["w"]/2 < 465 and 459 <= r["y"]+r["h"]/2 < 500)
                                   for r in crosses):
            return "ambiguous"
        if re.search(r"申請|招待|送信|削除|受け?取|確認|タップ|贈呈|呼び戻|詳しく|OK|[?？]", panel, re.I):
            return "protected"
        return "login_info"
    if gift_notice:
        if (hits or receipt is not None or calendar or taps or seen(image, "reminder") or seen(image, "milestone")):
            return "ambiguous"
        if not after_reward or not header or not gift:
            return "unknown"
        oks = [r for r in rows if clean(r["text"]).upper() == "OK"]
        if len(oks) > 1 or any(not (194 <= r["x"]+r["w"]/2 < 346 and 565 <= r["y"]+r["h"]/2 < 623) for r in oks):
            return "ambiguous"
        if _login_tap_visible(image):
            return "calendar"
        return "reward_ack"
    if len(hits) > 1:
        return "ambiguous"
    if variant:
        if calendar or taps or seen(image, "reminder") or seen(image, "milestone"):
            return "ambiguous"
        controls = [r for r in rows if re.fullmatch(r"受け?取[るり]!*|OK", clean(r["text"]), re.I)]
        if len(controls) > 1 or any(clean(r["text"]).upper() == "OK"
                                    or not (150 <= r["x"]+r["w"]/2 < 381 and 708 <= r["y"]+r["h"]/2 < 791)
                                    for r in controls):
            return "ambiguous"
        return _claim_prompt(image, "ticket", panel, checks, after_bonus, variant=True)
    if not hits:
        if header or calendar or taps:
            return "calendar"
        if home:
            checks["tap_crop"] = _login_tap_visible(image)
            if checks["tap_crop"]:
                return "calendar"
        return "home" if home else "unknown"
    kind = hits[0]
    if kind != "bonus":
        if gift or "ボーナス" in panel or kind == "notice" and "お知らせ" in panel:
            return kind
        if kind in ("reward", "ticket"):
            return _claim_prompt(image, kind, panel, checks, after_bonus)
        return "unknown"
    if len(taps) > 1 or misplaced:
        return "ambiguous"
    if checks["tap_exact"] and receipt is None:
        return "bonus"
    if "tap_crop" not in checks:
        checks["tap_crop"] = _login_tap_visible(image)
    return "bonus" if checks["tap_crop"] else "tap_wait"


def header_image(image):
    im = normalize(image)
    aligned = np.zeros_like(im)
    aligned[:100] = im[9:109]
    aligned[35:55, 18:126] = name_strip(im)
    aligned[414:462, 303:403] = im[414:462, 303:403]
    aligned[757:815, 452:531] = im[772:830, 452:531]
    return aligned


def _reward_digits(part, threshold):
    mask = np.uint8(part >= threshold) * 255
    x, y, w, h = cv.boundingRect(mask)
    if w < 5 or not 8 <= h <= 16:
        return None
    large = cv.resize(255-mask[y:y+h, x:x+w], None, fx=6, fy=6, interpolation=cv.INTER_CUBIC)
    data = cv.copyMakeBorder(large, 32, 32, 32, 32, cv.BORDER_CONSTANT, value=255)
    try:
        reply = subprocess.run(["/usr/bin/tesseract", "stdin", "stdout", "-l", "eng", "--psm", "7",
                                "-c", "tessedit_char_whitelist=0123456789"],
                               input=cv.imencode(".png", data)[1].tobytes(), capture_output=True,
                               timeout=2, check=True, env={"PATH": "/usr/bin:/bin", "OMP_THREAD_LIMIT": "1"})
    except (OSError, subprocess.SubprocessError):
        return None
    raw = reply.stdout.strip()
    return int(raw) if re.fullmatch(rb"(0|[1-9][0-9]{0,10})", raw) else None


def _reward_deltas(im):
    fields = (im[557:584, 339:414, 0], im[557:584, 441:510, 1],
              im[589:616, 59:184, 0], im[589:616, 209:346, 1])
    totals = []
    for field in fields:
        low = _reward_digits(field, 160)
        if low is None or low != _reward_digits(field, 180):
            return None
        totals.append(low)
    xp, new_xp, gold, new_gold = totals
    return new_xp - xp, new_gold - gold


def grass_rewards(im):
    return seen(im, "results") and _reward_deltas(im) == (9, 225)


def reward_panel(im):
    boxes = BOXES["results"]
    refs = patterns()["results"]
    return len(refs) == len(boxes) and all(same(feature(crop(im, boxes[i])), refs[i]) for i in (0, 2))


def reward_evidence(im):
    panel = reward_panel(im)
    result = dict(panel=panel, complete=False)
    if not panel:
        return result
    deltas = _reward_deltas(im)
    if deltas is not None:
        xp, gold = deltas
        kind = ("increased" if min(deltas) > 0 else "unchanged" if xp == gold == 0 else
                "decreased" if max(deltas) < 0 else "mixed")
        result.update(complete=True, xp_delta=xp, gold_delta=gold, change=kind)
    return result


def fraction(image):
    im = normalize(image)
    if left_stp(im):
        rows = left_stp_rows(im)
        if rows:
            return parse_balance(rows, minimum=3)
        part = im[81:98, 183:294, 1]
        bg = np.percentile(part, 20, axis=1, keepdims=True)
        masks = []
        for weight in (.45, .50, .60):
            mask = np.uint8(part >= np.clip(bg + (178 - bg) * weight, 105, 166)) * 255
            mask[:2] = mask[15:] = mask[:, :1] = 0
            masks.append(mask)
    else:
        aligned = header_image(im)
        value = recognize(aligned)
        if value:
            return value
        part = aligned[72:89, 280:394].min(axis=2)
        masks = [np.uint8(part >= threshold) * 255 for threshold in (158, 160, 163)]
    found = []
    for mask in masks:
        x, y, w, h = cv.boundingRect(mask)
        if not (38 <= w <= 110 and 11 <= h <= 16):
            continue
        large = cv.resize(255-mask[y:y+h, x:x+w], None, fx=7, fy=7, interpolation=cv.INTER_CUBIC)
        data = cv.copyMakeBorder(large, 35, 35, 35, 35, cv.BORDER_CONSTANT, value=255)
        try:
            reply = subprocess.run(["/usr/bin/tesseract", "stdin", "stdout", "-l", "eng", "--psm", "8",
                                    "-c", "tessedit_char_whitelist=0123456789/"],
                                   input=cv.imencode(".png", data)[1].tobytes(), capture_output=True, timeout=3,
                                   check=True, env={"PATH": "/usr/bin:/bin", "OMP_THREAD_LIMIT": "1"})
        except (OSError, subprocess.SubprocessError):
            return None
        match = re.fullmatch(rb"(0|[1-9]\d{0,3})/([1-9]\d{1,3})", reply.stdout.strip())
        if match:
            found.append(tuple(map(int, match.groups())))
    return found[0] if len(found) == 3 and len(set(found)) == 1 else None
