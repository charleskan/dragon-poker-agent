"""Local credential check for a single admin diagnostic, independent of input policy."""
import re

from drapo.registration import Unrecognized, clean, recognize
from .menus import CREDENTIALS
from .transfer_screen import CONTEXT, TITLE, rectangles


def sensitive(image):
    """Check a normalized 540 × 1200 frame only when saving an incident."""
    bars = rectangles(image)
    # The V08 transfer form has two fixed rows, even with the secrets hidden.
    rows = [y for x, y, w, h, *_ in bars if abs(x-95) <= 4 and abs(w-346) <= 4 and abs(h-30) <= 4]
    if all(any(abs(y-target) <= 4 for y in rows) for target in (512, 579)):
        return True

    # Do not transcribe the contents of a possible editor. Leave the original intact.
    if bars:
        image = image.copy()
        for x, y, w, h, *_ in bars:
            image[y:y+h, x:x+w] = 255
    try:
        labels = [clean(row["text"]) for row in recognize(image)]
    except Unrecognized:
        # The caller excludes active credential entry independently of OCR.
        return False

    # The public title link and the help menu's issue button contain no codes.
    text = "".join(label for label in labels if not TITLE.fullmatch(label)
                   and (bars or label not in ("パスキー発行", "パスワード設定")))
    return bool(CREDENTIALS.search(text) or CONTEXT.search(text) and (bars or re.search(r"[●•*]{4,}", text)))
