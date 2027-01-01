from contextlib import suppress
from functools import partial
import re

from drapo.registration import Unrecognized, clean, recognize as read_image
from .menus import CHARGE, CREDENTIALS, SESSION_CONFLICT, UNSAFE, protected_game
from .transfer_screen import CONTEXT, TITLE, rectangles
from .transfer_screen import UNSAFE as ACCOUNT_UNSAFE


recognize = partial(read_image, mark_words=True)
_BATTLE = re.compile(r"CPU|SPスキル|現在TURN|(?:DUNGEON|QUEST)CLEAR", re.I)
_DEFEAT = re.compile(r"全滅|敗北|負け|失敗|ゲームオーバー|game.?over|defeat|youlose|failed", re.I)
_PROMPT = re.compile(
    r"復活|再挑戦|再戦|リトライ|もう一度|回復|次へ|戻る|閉じる|はい|いいえ|同意|確認|キャンセル|"
    r"出発|送信|申請|タップ|タッチ|メニュー|ダウンロード|エラー|retry|revive|continue|replay|next|tap|touch|ok|\?", re.I)
_RESOURCE_SLOTS = {
    "coin": (8, 1040, 132, 1066), "coin_icon": (8, 1040, 132, 1066), "bag": (446, 1040, 533, 1066),
    "exp_left": (205, 1062, 295, 1085), "exp_right": (302, 1062, 386, 1085), "exp_ratio": (205, 1062, 386, 1085),
}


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


def _private_kind(rows, labels, full):
    parts = re.split(r"@|\d{6,}", full)
    if len(parts) != 2 or protected_game(rows) or re.search(r"\d{8,}", full):
        return "other"
    if "@" in full and "@" not in labels:
        return "other"
    text = "".join(parts)
    if (_protected([{"text": text}], text) or _local_reason(text, False) is not None
            or any(_BATTLE.sub("", part).strip("!") for part in parts)):
        return "other"
    return "symbol" if "@" in full else "digits"


def _hard_risk(full, *, numbers=True):
    if CHARGE.search(full) or re.search(r"消費|有償|[竜龍]石|チャージ|ガチャ|売却|交換|使用|buy|pay|spend|[¥￥$]", full, re.I):
        return "transaction"
    if (SESSION_CONFLICT.search(full) or CONTEXT.search(full) or ACCOUNT_UNSAFE.search(full)
            or CREDENTIALS.search(full) or UNSAFE.search(full)
            or (numbers and re.search(r"\d{6,}", full))
            or re.search(r"入力|ログイン|個人情報|氏名|名前|住所|電話|暗証|コード|連絡|登録|セッション|[●•*]{4,}|"
                         r"account|login|(?:user|player)id|phone|email|address|session|www\.", full, re.I)):
        return "private"


def _local_reason(full, protected):
    risk = _hard_risk(full)
    if risk:
        return risk
    if _DEFEAT.search(full):
        return "defeat"
    if _PROMPT.search(full):
        return "prompt"
    battle = _BATTLE.sub("", full)
    if battle == full:
        return "unknown"
    if protected:
        rest = re.sub(r"チャット|フレンド|メッセージ|chat|message", "", battle, flags=re.I)
        if rest == battle or rest.strip("!"):
            return "unknown"


def _pair_hazard(full):
    return (_hard_risk(full, numbers=False)
            or _PROMPT.search(full) or re.search(r"継続|続行|再開|コンテ[ィイ]?ニュー|もう一回|再試行|やり直し|"
                                              r"リベンジ|resume|revival|cancel|confirm|input|pin|id[:\d]", full, re.I)
            or re.search(r"\d{1,4}-\d{2,4}-\d{3,4}", full))


def _block_source(full, labels, numbers_ok):
    if protected_game([dict(text=full)]) or _pair_hazard(full.replace("@", "")):
        return "hard"
    residue = [s for s in labels if not re.fullmatch(r"チャット|フレンド|メッセージ|chat|message|@|[0-9]{6,7}", s, re.I)]
    text = "".join(residue)
    if _pair_hazard(text.replace("@", "")) or protected_game([dict(text=text)]):
        return "hard"
    if (numbers_ok and full.count("@") <= 1 and len(residue) < len(labels)
            and all(not re.sub(_BATTLE.pattern + "|GAMEOVER", "", s, flags=re.I).strip("!") for s in residue)):
        return "masked"
    return "other"


def _block_rows(full, labels, rows):
    text = full.replace("@", "")
    if _protected([dict(text=text)], text):
        return {}
    spans = []
    offset = 0
    for label, row in zip(labels, rows):
        spans.append((offset, offset + len(label), row))
        offset += len(label)
    if offset != len(full):
        return {}
    flags = {}
    resource = True
    for match in re.finditer(r"@|\d{6,}", full):
        hits = [(a, b, row) for a, b, row in spans if a < match.end() and match.start() < b and a < b]
        if len(hits) == 1 and hits[0][:2] == match.span() and re.fullmatch(r"[0-9]{6,7}", match[0]):
            continue
        flags["joined" if len(hits) > 1 else "symbol" if match[0] == "@" else "numbers"] = True
        for _, _, row in hits:
            if not {"x", "y", "w", "h"} <= row.keys():
                return {}
            x, y, w, h = row["x"], row["y"], row["w"], row["h"]
            if not (all(type(n) is int for n in (x, y, w, h))
                    and 0 <= x < x + w <= 540 and 1040 <= y < y + h <= 1120):
                resource = False
    return dict(flags, resource=resource)


def _other_block(pair, key):
    kinds = [{k for k in ("numbers", "joined", "symbol") if risk.get(k) is True} for risk in pair]
    for risk, tags in zip(pair, kinds):
        if not tags and risk.get("missing") is not True and _veto(risk, key) is not None:
            return "other"
    if any(risk.get("missing") is True for risk in pair):
        return "missing"
    found = kinds[0] | kinds[1]
    if not found:
        return "other"
    kind = found.pop() if len(found) == 1 else "mixed"
    if kinds[0] == kinds[1] and "joined" not in kinds[0] and all(risk.get("resource") is True for risk in pair):
        return "resource_" + kind
    return kind


def _resource_slot(label, row):
    if row.get("single_word") is not True or re.search(r"\s", row["text"]):
        return
    return _resource_shape(label, row)


def _resource_shape(label, row):
    x, y, w, h = (row.get(k) for k in ("x", "y", "w", "h"))
    if not (all(type(n) is int for n in (x, y, w, h)) and 4 * len(label) <= w and 8 <= h <= 26):
        return
    right = x + w
    if 1040 <= y and y + h <= 1066:
        if 8 <= x <= 24 and 34 <= right <= 132 and re.fullmatch(r"@(?:0|[1-9][0-9]{0,10})", label):
            return "coin_icon"
        if 28 <= x and right <= 132 and re.fullmatch(r"[1-9][0-9]{5,10}", label):
            return "coin"
        if 446 <= x and right <= 533 and re.fullmatch(r"[1-9][0-9]{5,7}", label):
            return "bag"
    if 1062 <= y and y + h <= 1085 and 205 <= x and right <= 386:
        if x < 295 and right > 302 and re.fullmatch(r"(?:0|[1-9][0-9]{0,7})/[1-9][0-9]{0,7}", label):
            return "exp_ratio"
        if re.fullmatch(r"[1-9][0-9]{5,7}", label):
            if right <= 295:
                return "exp_left"
            if x >= 302:
                return "exp_right"


def _observed_slot(label, row):
    if row.get("words_complete") is not True:
        return
    slot = _resource_shape(label, row)
    if slot == "coin_icon":
        box = row.get("coin_mark_box")
        if type(box) is not tuple or len(box) != 4 or not all(type(v) is int for v in box):
            return
        x, y, w, h = box
        if not (x == row["x"] and 9 <= x and w >= 4 and x+w <= 28 and h >= 8
                and max(1042, row["y"]) <= y and y+h <= min(1065, row["y"] + row["h"])):
            return
    return slot


def _resource_slots(labels, rows, slot_for=_resource_slot):
    slots = {}
    for label, row in zip(labels, rows):
        if re.search(r"@|\d{6,}", label):
            slot = slot_for(label, row)
            if not slot or slot in slots:
                return {}
            slots[slot] = True
    if ("coin" in slots and "coin_icon" in slots
            or "exp_ratio" in slots and ("exp_left" in slots or "exp_right" in slots)):
        return {}
    return slots


def _pair_risk(full, labels, protected):
    opposed = re.search(r"撤退|未クリア|not(?:dungeon|quest)?clear", full, re.I)
    clear = not (opposed or _DEFEAT.search(full))
    risk = dict(dungeon=clear and "QUESTCLEAR" not in full.upper(),
                quest=clear and "DUNGEONCLEAR" not in full.upper(),
                loss=not (opposed or re.search(r"勝利|クリア|victory|win|clear", full, re.I)))
    numbers_ok = re.findall(r"\d{6,}", full) == [s for s in labels if re.fullmatch(r"[0-9]{6,7}", s)]
    if protected or _pair_hazard(full) or not numbers_ok:
        risk["blocked"] = True
        with suppress(Exception):
            risk[_block_source(full, labels, numbers_ok)] = True
    return risk


def _resource_only(risk, labels, rows, slots):
    areas = [_RESOURCE_SLOTS[k] for k in slots]
    remaining = []
    for label, row in zip(labels, rows):
        if not label or re.search(r"@|\d{6,}", label):
            continue
        if {"x", "y", "w", "h"} <= row.keys():
            x, y, w, h = (row[k] for k in ("x", "y", "w", "h"))
            if any(x < r and x+w > l and y < b and y+h > t for l, t, r, b in areas):
                return False
        remaining.append(label)
    text = "".join(remaining)
    if (not any(c.isalnum() for c in text) or any(re.fullmatch(r"(?:u?id|番号)[:#]?", s, re.I) for s in remaining)
            or re.search(r"ホーム|ショップ|タイトル|お知らせ|ダンジョン選択|難易度選択|プレゼント|マイページ|"
                         r"home|shop|lobby|signout|logout|username|not(?:gameover|defeat|victory|win)", text, re.I)):
        return False
    residual = _pair_risk(text, remaining, _protected([dict(text=text)], text))
    return not residual.get("blocked") and all(not risk[k] or residual[k] for k in ("dungeon", "quest", "loss"))


def _independent_page(risk, full, labels, rows):
    if (risk.get("dungeon") is not True or risk.get("hard") or risk.get("joined")
            or risk.get("blocked") and not (risk.get("other") and risk.get("resource"))):
        return False
    remaining = "".join(s for s in labels if not re.search(r"@|\d{6,}", s))
    if re.search(r"mail|tel|contact|アドレス|@[\w.-]+\.\w+", full + " " + remaining, re.I):
        return False
    slots = _resource_slots(labels, rows, _observed_slot)
    if not slots and re.search(r"@|\d{6,}", full):
        return False
    return _resource_only(risk, labels, rows, slots)


def _veto(risk, key):
    if risk.get("saw_clear" if key == "loss" else "saw_defeat") is True:
        return "conflict"
    if risk.get("blocked") is True or type(risk.get(key)) is not bool:
        return "blocked"
    if not risk[key]:
        return "conflict"


def paired_veto(image, image2, word, first, rejection, *, hud_status=None):
    if rejection is not None:
        rejection.pop("resource_check", None)
        rejection.pop("hud_status", None)
        rejection.pop("independent_clear", None)
    key = {"defeat": "loss", "DUNGEONCLEAR": "dungeon", "QUESTCLEAR": "quest"}[word]
    if first is None:
        first = {}
        image_safety(image, caption=True, pair_risk=first)
    result = _veto(first, key)
    second = {}
    if result is None:
        image_safety(image2, caption=True, pair_risk=second)
        result = _veto(second, key)
    elif result == "blocked" and rejection is not None:
        try:
            image_safety(image2, caption=True, pair_risk=second)
        except Exception:
            second.clear()
            second["missing"] = True
    if result == "blocked" and rejection is not None:
        pair = first, second
        if any(risk.get(key) is False for risk in pair):
            rejection["block"] = "conflict"
        elif any(risk.get("hard") is True for risk in pair):
            rejection["block"] = "hard"
        elif all(risk.get(key) is True and (risk.get("masked") is True or _veto(risk, key) is None) for risk in pair):
            rejection["block"] = "masked"
        else:
            rejection["block"] = _other_block(pair, key)
            if rejection["block"] in ("resource_numbers", "resource_symbol", "resource_mixed"):
                slots = [{k for k in _RESOURCE_SLOTS if risk.get(k) is True} for risk in pair]
                if not all(slots):
                    rejection["resource_check"] = "token"
                elif slots[0] != slots[1]:
                    rejection["resource_check"] = "position"
                else:
                    rejection["resource_check"] = "matched"
                    if (hud_status == ("defeat" if key == "loss" else "clear")
                            and all(risk.get("resource_only") is True and risk.get(key) is True for risk in pair)):
                        rejection["hud_status"] = hud_status
            if (hud_status == "clear" and word == "DUNGEONCLEAR"
                    and all(r.get("independent_clear") is True and r.get(key) is True
                            and not (r.get("hard") or r.get("missing") or r.get("saw_defeat"))
                            for r in pair)):
                rejection["independent_clear"] = True
    return result


def image_safety(image, *, caption=False, rejection=None, pair_risk=None):
    def blocked(reason):
        if caption and pair_risk is not None and reason == "fields":
            pair_risk["hard"] = True
        if caption and pair_risk is not None and reason == "unreadable":
            pair_risk["missing"] = True
        if rejection is not None:
            rejection["reason"] = reason
            if caption and reason in ("fields", "unreadable"):
                rejection.update(local_safe=False, local_reason=reason)
        return "blocked"

    if caption and rejection is not None:
        rejection.pop("private_kind", None)
    if caption and pair_risk is not None:
        pair_risk.clear()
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
        protected = _protected(recognized, full)
        if pair_risk is not None:
            with suppress(Exception):
                pair_risk.update(_pair_risk(full, labels, protected))
                if pair_risk.get("blocked") and not pair_risk.get("hard"):
                    pair_risk.update(_block_rows(full, labels, recognized))
                    if pair_risk.get("resource") is True:
                        slots = _resource_slots(labels, recognized)
                        pair_risk.update(slots)
                        if slots and pair_risk.get("other") is True and not pair_risk.get("joined"):
                            pair_risk["resource_only"] = _resource_only(pair_risk, labels, recognized, slots)
                if _independent_page(pair_risk, full, labels, recognized):
                    pair_risk["independent_clear"] = True
        if rejection is not None:
            reason = _local_reason(full, protected)
            rejection.update(local_safe=reason is None, local_reason=reason)
            if reason == "private":
                rejection["private_kind"] = _private_kind(recognized, labels, full)
        if protected:
            if rejection is not None and _isolated_symbol(labels, full):
                return blocked("symbol_only")
            return blocked("sensitive")

    text = "".join(label for label in labels if not TITLE.fullmatch(label)
                   and (bars or label not in ("パスキー発行", "パスワード設定")))
    if CREDENTIALS.search(text) or CONTEXT.search(text) and (bars or re.search(r"[●•*]{4,}", text)):
        if caption and pair_risk is not None:
            pair_risk.update(blocked=True, hard=True)
        if caption and rejection is not None:
            rejection.update(local_safe=False, local_reason="private", private_kind="other")
        return blocked("sensitive")
    if caption and not re.search(r"CPU|SPスキル|現在TURN", full, re.I):
        return "hud_unreadable"
    return "safe"
