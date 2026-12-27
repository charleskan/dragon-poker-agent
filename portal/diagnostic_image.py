import re

from drapo.registration import Unrecognized, clean, recognize
from .menus import CREDENTIALS
from .transfer_screen import CONTEXT, TITLE, rectangles


def sensitive(image):
    bars = rectangles(image)
    rows = [y for x, y, w, h, *_ in bars if abs(x-95) <= 4 and abs(w-346) <= 4 and abs(h-30) <= 4]
    if all(any(abs(y-target) <= 4 for y in rows) for target in (512, 579)):
        return True

    if bars:
        image = image.copy()
        for x, y, w, h, *_ in bars:
            image[y:y+h, x:x+w] = 255
    try:
        labels = [clean(row["text"]) for row in recognize(image)]
    except Unrecognized:
        return False

    text = "".join(label for label in labels if not TITLE.fullmatch(label)
                   and (bars or label not in ("パスキー発行", "パスワード設定")))
    return bool(CREDENTIALS.search(text) or CONTEXT.search(text) and (bars or re.search(r"[●•*]{4,}", text)))
