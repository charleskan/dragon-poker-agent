import re

from drapo.registration import Unrecognized, clean, recognize
from .menus import CREDENTIALS, SESSION_CONFLICT, UNSAFE, protected_game
from .transfer_screen import CONTEXT, TITLE, rectangles
from .transfer_screen import UNSAFE as ACCOUNT_UNSAFE


def sensitive(image, *, caption=False):
    return image_safety(image, caption=caption) != "safe"


def _protected(rows, full):
    return (protected_game(rows) or SESSION_CONFLICT.search(full) or UNSAFE.search(full)
            or re.search(r"チャット|メッセージ|入力|ログイン|フレンド|chat|message|login", full, re.I))


def _isolated_symbol(labels, full):
    if full.count("@") != 1 or "@" not in labels or not re.search(r"(?<![\w.+%-])@(?![\w.+%-])", full):
        return False
    text = full.replace("@", "")
    return not (_protected([{"text": text}], text) or CONTEXT.search(text) or ACCOUNT_UNSAFE.search(text)
                or re.search(r"[●•*]{4,}", text))


def image_safety(image, *, caption=False, rejection=None):
    def blocked(reason):
        if rejection is not None:
            rejection["reason"] = reason
        return "blocked"

    bars = rectangles(image)
    if caption and bars:
        return blocked("fields")
    rows = [y for x, y, w, h, *_ in bars if abs(x-95) <= 4 and abs(w-346) <= 4 and abs(h-30) <= 4]
    if all(any(abs(y-target) <= 4 for y in rows) for target in (512, 579)):
        return blocked("fields")

    if bars:
        image = image.copy()
        for x, y, w, h, *_ in bars:
            image[y:y+h, x:x+w] = 255
    try:
        recognized = recognize(image)
        labels = [clean(row["text"]) for row in recognized]
    except Unrecognized:
        return blocked("unreadable") if caption else "safe"

    if caption:
        full = "".join(labels)
        if not any(c.isalnum() for c in full):
            return blocked("unreadable")
        if _protected(recognized, full):
            if rejection is not None and _isolated_symbol(labels, full):
                return blocked("symbol_only")
            return blocked("sensitive")

    text = "".join(label for label in labels if not TITLE.fullmatch(label)
                   and (bars or label not in ("パスキー発行", "パスワード設定")))
    if CREDENTIALS.search(text) or CONTEXT.search(text) and (bars or re.search(r"[●•*]{4,}", text)):
        return blocked("sensitive")
    if caption and not re.search(r"CPU|SPスキル|現在TURN", full, re.I):
        return "hud_unreadable"
    return "safe"
