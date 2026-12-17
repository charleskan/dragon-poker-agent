"""One bounded second opinion. Only the calling state machine can authorize an input."""
from dataclasses import dataclass
import re
from time import monotonic

import numpy as np

from drapo.device import PACKAGE
from drapo.jev import Box, Decision, JevError
from drapo.jev_screen import _still
from drapo.registration import Unrecognized, clean, recognize
from .menus import UNSAFE
from .transfer_screen import CONTEXT, DENIED, TITLE, UNSAFE as ACCOUNT, rectangles


@dataclass(frozen=True)
class Proposal:
    kind: str
    frame: object = None
    point: tuple | None = None


_BLOCKED = "未能安全核對遊戲畫面，已停止操作。"


class _Rejected(JevError):
    def __init__(self, reason, *, called=True):
        self.reason, self.called = reason, called
        super().__init__(_BLOCKED)


def choose(phase, image, actions) -> Decision:
    """Use the secondary model only. Never pass the primary client's credentials."""
    from drapo import vision_agent

    if not isinstance(actions, (set, frozenset, list, tuple)) or not set(actions) <= _TARGETS.keys():
        raise _Rejected("invalid", called=False)
    result = vision_agent.decide(image, actions, phase=phase)
    if not isinstance(result, Decision) or result.choice not in (*actions, "wait", "stop"):
        raise _Rejected("invalid")
    if result.choice in actions:
        b = result.box
        if (not isinstance(b, Box) or not 0 <= b.left < b.right <= 1 or not 0 <= b.top < b.bottom <= 1
                or not .025 <= b.right - b.left <= .6 or not .008 <= b.bottom - b.top <= .095):
            raise _Rejected("invalid")
        if (not .9 <= result.confidence <= 1 or not .9 <= result.probability <= 1
                or not .95 <= result.valid <= 1 or not .9 <= b.confidence <= 1):
            raise _Rejected("low_confidence")
    return result


_RISK = re.compile(
    r"パスキー|パスワード|ユーザ[ー]?名|ログアウト|他の端末|別の端末|ほかの端末|他のデバイス|同時|重複|接続切れ|"
    r"エラー|失敗|再接続|中断|規約|同意|許可|承諾|プライバシー|課金|有料|有償|竜石|ガチャ|"
    r"送信|個人情報|外部|ショップ|購入|広告|¥|[$￥]|\d+円|[●*]{3}|\d{7,}|"
    r"pass(key|code|word)|username|account|consent|accept|permission|payment|loginid|conflict|error|"
    r"機種変更|引繼|密碼|使用條款|另一部|別端末|他端末|利用中|ログイン(?!ボーナス|プレゼント|報酬|日数)|"
    r"他の機器|データ連携|利用規約|利用条件|privacy|terms|anotherdevice|sign.?out|purchase", re.I)
_CLOSE = re.compile(r"閉じる|とじる|close|×|x", re.I)
_YES = re.compile(r"OK|ダウンロード(?:する)?", re.I)
_START = re.compile(r"(?:touch|tap)(?:to|the)?(?:start|screen)|タッチしてスタート|ゲームスタート", re.I)
_LOADING = re.compile(r"通信中|読み込み中|ロード中|loading|ダウンロード中", re.I)
_TARGETS = {"transfer": TITLE, "notice": _CLOSE, "download": _YES}


def _require(ok):
    if not ok:
        raise Unrecognized(_BLOCKED)


def _inspect(visit, frame, before):
    """Allow inspection by stage, without predicting the model's answer from OCR."""
    visit.check()
    im = frame.image
    _require(frame.package == PACKAGE and frame.seq == visit.sequence and im.shape == (1200, 540, 3)
             and im.dtype == np.uint8 and not rectangles(im))
    lease = visit.rental.lease
    _require(lease.get("restored") is True and not lease.get("imported")
             and not visit.runner.current.get("transferStep"))
    if before:
        _require(visit.runner.vmos_transfer is True and not lease.get("transfer_sent")
                 and not lease.get("transfer_confirmed"))
    else:
        _require(lease.get("transfer_sent") is True and lease.get("transfer_confirmed") is True)

    rows = recognize(im)
    body = "".join(clean(r["text"]) for r in rows if not TITLE.fullmatch(clean(r["text"])))
    _require(not any(p.search(body) for p in (UNSAFE, ACCOUNT, CONTEXT, DENIED, _RISK)))
    # A foreground dialog may cover only part of the loading screen.
    controls = any(_CLOSE.fullmatch(clean(r["text"])) or _YES.fullmatch(clean(r["text"])) for r in rows)
    if (not rows and (before or np.all(im == im[0, 0]))) or (_LOADING.search(body) and not controls):
        return None, rows
    if before:
        _require(_START.search(body) and sum(bool(TITLE.fullmatch(clean(r["text"]))) for r in rows) == 1)
        actions = {"transfer"}
    else:
        downloaded = lease.get("download_sent") is True
        _require(visit.runner.vmos_download is True or downloaded)
        actions = {"notice"} if downloaded else {"notice", "download"}
    visit.phone.check_game()
    shown = re.findall(rb"\bmInputShown=(\S+)", visit.phone.cmd("shell", "dumpsys", "input_method"))
    _require(shown and all(v == b"false" for v in shown))
    visit.check()
    _require(0 <= monotonic() - frame.captured <= 8)
    return actions, rows


def _ground(action, point, rows):
    """Require the chosen label locally on both frames. A bare OK can never authorize a download."""
    if action == "download":
        body = "".join(clean(r["text"]) for r in rows)
        _require("ダウンロード" in body and "データ" in body)
    row, = [r for r in rows if r["confidence"] >= .65 and _TARGETS[action].fullmatch(clean(r["text"]))]
    x, y, w, h = (row[k] for k in ("x", "y", "w", "h"))
    _require(0 < w <= 300 and 0 < h <= 80 and x <= point[0] < x+w and y <= point[1] < y+h)


def decide(visit, frame, *, before_transfer=False):
    """Never send input, replay a proposal or log OCR text, secrets or unmasked frames."""
    from drapo.jev_engine import model_image
    from drapo.vision_agent import MODEL

    log = getattr(visit.runner, "screen_log", None)
    stage = "transfer" if before_transfer else "login"
    safe = result = None
    called = False
    action, outcome, reason = "stop", "rejected", "protected"
    try:
        visit.rental.update()
        allowed, rows = _inspect(visit, frame, before_transfer)
        if allowed is None:
            if log is not None:
                log.known()
                log = None
            return Proposal("wait")
        safe = model_image(frame.image)
        safe[-24:] = 0
        if log is not None:
            log.unknown(stage, image=safe)
        reason = "cancelled"
        visit.check()
        _require(0 <= monotonic() - frame.captured <= 8)
        called = True
        result = choose(stage, safe, allowed)
        action = result.choice
        visit.check()
        if action == "wait":
            outcome, reason = "waiting", ""
            return Proposal("wait")
        if action == "stop":
            outcome, reason = "stopped", "risk"
            raise Unrecognized(_BLOCKED)
        reason = "invalid"
        _require(action in allowed)
        b = result.box
        point = (round((b.left + b.right) * 270), round((b.top + b.bottom) * 600))
        _ground(action, point, rows)
        reason = "stale"
        fresh = visit.capture()
        _require(fresh.seq == frame.seq + 1 and _still(frame.image, fresh.image, b))
        current, targets = _inspect(visit, fresh, before_transfer)
        _require(current == allowed and monotonic() - frame.captured <= 12)
        _ground(action, point, targets)
        outcome, reason = "proposed", ""
        return Proposal(action, fresh, point)
    except JevError as exc:
        called = getattr(exc, "called", called)
        reason = getattr(exc, "reason", "unavailable")
        outcome = "rejected" if isinstance(exc, _Rejected) else "failed"
        raise Unrecognized(_BLOCKED) from None
    except Exception:
        raise Unrecognized(_BLOCKED) from None
    finally:
        if log is not None:
            if safe is None:
                log.unknown(stage, image=None)
            log.decision(model=MODEL, action=action, outcome=outcome, reason=reason,
                         confidence=result.confidence if result else None,
                         elapsed_ms=result.elapsed_ms if result else 0, called=called)
