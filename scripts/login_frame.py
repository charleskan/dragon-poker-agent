import re
import subprocess

import cv2 as cv
import numpy as np

from drapo.registration import clean
from portal.menus import normalize
from portal.transfer_screen import rectangles
from portal.vmos_panels import (
    BOXES, BUTTONS, LOGIN_TEMPLATES, TICKET_ANCHORS, _login_risk, crop, feature, info_layout, patterns, same, seen,
)


_TEMPLATES = (*LOGIN_TEMPLATES, "reminder", "milestone", "home")
_CROPS = ("reward", "ticket", "notice")
_BUTTONS = {"ok": "OK", "close": "閉じる", "receive": "受け取る", "confirm": "確認",
            "next": "次へ", "tap": "TAP!?SCREEN!?"}
_WORDS = {"notice": "お知らせ|おしらせ|告知", "login_bonus": "ログイン.*ボーナス",
          "gift": "プレゼント|獲得|報酬|無料|配布|受け取", "event": "イベント|開催|キャンペーン",
          "ticket": "チケット|券", "day": "[0-9]+日目"}
_REGION = (*_BUTTONS, *_WORDS, "button_unique", "button_multiple", "unreadable", "risk")
_RISKS = ("credentials", "session", "at_mark", "spend", "draw", "account", "currency", "choice", "protected")
LOGIN_FLAGS = frozenset((
    "blocked", "home", "other_screen", "fields", "popup", "button_shifted", "ocr_error", "template_reward_ack",
    "template_login_info",
    *(f"risk_{name}" for name in _RISKS),
    *(f"template_{name}" for name in _TEMPLATES),
    *(f"template_{name}_{i}" for name in _TEMPLATES for i in range(len(BOXES[name]))),
    *(f"{prefix}{key}" for prefix in ("", *(f"{name}_crop_" for name in _CROPS)) for key in _REGION),
))


def _inside(row, box):
    x, y, w, h = box
    return x <= row["x"] + row["w"]/2 < x+w and y <= row["y"] + row["h"]/2 < y+h


def _inspect(flags, rows, prefix):
    rows = [dict(r, text=clean(r["text"])) for r in rows]
    text = "".join(r["text"] for r in rows)
    panel = rows if prefix else [r for r in rows if 100 <= r["y"] < 1050]
    body = "".join(r["text"] for r in panel)
    flags[prefix + "unreadable"] = not body
    risk = _login_risk(rows, text, body)
    if risk:
        flags["risk"] = flags[prefix + "risk"] = True
        if risk in _RISKS:
            flags[f"risk_{risk}"] = True
    for key, pattern in _WORDS.items():
        flags[prefix + key] = bool(re.search(pattern, body))
    buttons = []
    for row in rows:
        for key, pattern in _BUTTONS.items():
            if re.fullmatch(pattern, row["text"], re.I):
                buttons.append(row)
                if row["confidence"] >= .5:
                    flags[prefix + key] = True
    flags[prefix + "button_unique"] = len(buttons) == 1 and bool(buttons[0]["confidence"] >= .5)
    flags[prefix + "button_multiple"] = len(buttons) > 1
    if prefix:
        flags["popup"] |= flags[prefix + "button_unique"] or flags[prefix + "button_multiple"]
    else:
        targets = [BOXES[name][0 if name == "bonus" else -1] for name in _TEMPLATES if name != "home"]
        flags["button_shifted"] = any(not any(_inside(r, box) for box in targets) for r in buttons)
        flags["popup"] |= any(100 <= r["y"] < 1050 for r in buttons)


def inspect_login(image, read) -> dict[str, bool]:
    flags = dict.fromkeys(LOGIN_FLAGS, False)
    try:
        if not isinstance(image, np.ndarray) or image.dtype != np.uint8 or not image.size:
            raise ValueError
        im = normalize(image)
        flags["fields"] = bool(rectangles(im))
        for name in _TEMPLATES:
            for i, (box, ref) in enumerate(zip(BOXES[name], patterns()[name], strict=True)):
                flags[f"template_{name}_{i}"] = bool(same(feature(crop(im, box)), ref))
            flags[f"template_{name}"] = all(flags[f"template_{name}_{i}"] for i in range(len(BOXES[name])))
        flags["other_screen"] = any(seen(im, name) for name in ("title", "download", "depart", "depart_414"))
        flags["template_reward_ack"] = bool(seen(im, "reward_ack"))
        flags["template_login_info"] = bool(seen(im, "login_info"))
        flags["popup"] = flags["template_reward_ack"] or any(
            flags[f"template_{name}"] for name in BUTTONS if name in _TEMPLATES)
        flags["popup"] |= all(flags[f"template_ticket_{i}"] for i in TICKET_ANCHORS)
        flags["popup"] |= flags["template_login_info"] or bool(info_layout(im))
        flags["blocked"] = flags["other_screen"] or flags["popup"]
        flags["home"] = flags["template_home"] and not flags["blocked"]
        _inspect(flags, read(im), "")
        for name in _CROPS:
            region = crop(im, BOXES[name][-1])
            _inspect(flags, read(cv.resize(region, None, fx=3, fy=3)), f"{name}_crop_")
    except (KeyError, TypeError, ValueError, RuntimeError, OSError, subprocess.SubprocessError, cv.error):
        flags["ocr_error"] = True
    return flags
