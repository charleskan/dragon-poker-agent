from contextlib import suppress
import re

from drapo.registration import Unrecognized, clean, recognize
from .menus import CHARGE, CREDENTIALS, SESSION_CONFLICT, UNSAFE, protected_game
from .transfer_screen import CONTEXT, TITLE, rectangles
from .transfer_screen import UNSAFE as ACCOUNT_UNSAFE


_BATTLE = re.compile(r"CPU|SPスキル|現在TURN|(?:DUNGEON|QUEST)CLEAR", re.I)
_DEFEAT = re.compile(r"全滅|敗北|負け|失敗|ゲームオーバー|game.?over|defeat|youlose|failed", re.I)
_PROMPT = re.compile(
    r"復活|再挑戦|再戦|リトライ|もう一度|回復|次へ|戻る|閉じる|はい|いいえ|同意|確認|キャンセル|"
    r"出発|送信|申請|タップ|タッチ|メニュー|ダウンロード|エラー|retry|revive|continue|replay|next|tap|touch|ok|\?", re.I)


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


def _pair_risk(full, labels, protected):
    if (protected or _hard_risk(full, numbers=False)
            or _PROMPT.search(full) or re.search(r"継続|続行|再開|コンテ[ィイ]?ニュー|もう一回|再試行|やり直し|"
                                              r"リベンジ|resume|revival|cancel|confirm|input|pin|id[:\d]", full, re.I)
            or re.search(r"\d{1,4}-\d{2,4}-\d{3,4}", full)
            or re.findall(r"\d{6,}", full) != [s for s in labels if re.fullmatch(r"[0-9]{6,7}", s)]):
        return {}
    opposed = re.search(r"撤退|未クリア|not(?:dungeon|quest)?clear", full, re.I)
    clear = not (opposed or _DEFEAT.search(full))
    return dict(dungeon=clear and "QUESTCLEAR" not in full.upper(),
                quest=clear and "DUNGEONCLEAR" not in full.upper(),
                loss=not (opposed or re.search(r"勝利|クリア|victory|win|clear", full, re.I)))


def paired_veto(image, word, risk=None):
    if risk is None:
        risk = {}
        image_safety(image, caption=True, pair_risk=risk)
    if risk.get("saw_clear" if word == "defeat" else "saw_defeat") is True:
        return "conflict"
    key = {"defeat": "loss", "DUNGEONCLEAR": "dungeon", "QUESTCLEAR": "quest"}[word]
    if risk.get("blocked") is True or type(risk.get(key)) is not bool:
        return "blocked"
    if not risk[key]:
        return "conflict"


def image_safety(image, *, caption=False, rejection=None, pair_risk=None):
    def blocked(reason):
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
            pair_risk.clear()
        if caption and rejection is not None:
            rejection.update(local_safe=False, local_reason="private", private_kind="other")
        return blocked("sensitive")
    if caption and not re.search(r"CPU|SPスキル|現在TURN", full, re.I):
        return "hud_unreadable"
    return "safe"
