import re

from drapo.registration import Unrecognized, clean, recognize
from .menus import CREDENTIALS, SESSION_CONFLICT, UNSAFE, protected_game
from .transfer_screen import CONTEXT, TITLE, rectangles


def sensitive(image, *, caption=False):
    return image_safety(image, caption=caption) != "safe"


def image_safety(image, *, caption=False):
    bars = rectangles(image)
    if caption and bars:
        return "blocked"
    rows = [y for x, y, w, h, *_ in bars if abs(x-95) <= 4 and abs(w-346) <= 4 and abs(h-30) <= 4]
    if all(any(abs(y-target) <= 4 for y in rows) for target in (512, 579)):
        return "blocked"

    if bars:
        image = image.copy()
        for x, y, w, h, *_ in bars:
            image[y:y+h, x:x+w] = 255
    try:
        recognized = recognize(image)
        labels = [clean(row["text"]) for row in recognized]
    except Unrecognized:
        return "blocked" if caption else "safe"

    if caption:
        full = "".join(labels)
        if (not any(c.isalnum() for c in full) or protected_game(recognized)
                or SESSION_CONFLICT.search(full) or UNSAFE.search(full)
                or re.search(r"チャット|メッセージ|入力|ログイン|フレンド|chat|message|login", full, re.I)):
            return "blocked"

    text = "".join(label for label in labels if not TITLE.fullmatch(label)
                   and (bars or label not in ("パスキー発行", "パスワード設定")))
    if CREDENTIALS.search(text) or CONTEXT.search(text) and (bars or re.search(r"[●•*]{4,}", text)):
        return "blocked"
    if caption and not re.search(r"CPU|SPスキル|現在TURN", full, re.I):
        return "hud_unreadable"
    return "safe"
