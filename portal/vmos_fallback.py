"""Screen public login frames locally. Only the calling state machine can authorize input."""
from dataclasses import dataclass
import re
from time import monotonic

import numpy as np

from drapo import vision_agent
from drapo.device import PACKAGE
from drapo.jev import Box, Decision, JevError
from drapo.jev_engine import model_image
from drapo.jev_screen import _still
from drapo.registration import Unrecognized, clean, recognize
from .jev_menu import frame_evidence, read_menu, record_decision
from .menu_session import FrameWindow, MENU_MAX_AGE, WAIT
from .menus import UNSAFE
from .transfer_screen import CONTEXT, DENIED, TITLE, UNSAFE as ACCOUNT, rectangles
from .vmos_panels import BUTTONS, download_point, seen


@dataclass(frozen=True)
class Proposal:
    kind: str
    frame: object = None
    point: tuple | None = None
    source: str = "model"


_BLOCKED = "未能安全核對遊戲畫面，已停止操作。"


class _Rejected(JevError):
    def __init__(self, reason, *, called=True):
        self.reason, self.called = reason, called
        super().__init__(_BLOCKED)


def choose(phase, image, actions) -> Decision:
    """Use the secondary model only. Never pass the primary client's credentials."""
    if not isinstance(actions, (set, frozenset, list, tuple)) or not set(actions) <= _TARGETS.keys():
        raise _Rejected("invalid", called=False)
    return _validate(vision_agent.decide(image, actions, phase=phase), actions)


def _validate(result, actions):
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
    r"エラー|失敗|再接続|中断|規約|同意|許可|承諾|プライバシー|課金|有料|有償|"
    r"送信|個人情報|外部|購入|¥|[$￥]|\d+円|[●*]{3}|\d{7,}|"
    r"pass(key|code|word)|username|account|consent|accept|permission|payment|loginid|conflict|error|"
    r"機種変更|引繼|密碼|使用條款|另一部|別端末|他端末|利用中|ログイン(?!ボーナス|プレゼント|報酬|日数)|"
    r"他の機器|データ連携|利用規約|利用条件|privacy|terms|anotherdevice|sign.?out|purchase", re.I)
_MENTION = re.compile(r"竜石|ガチャ|ショップ|広告")
_CLOSE = re.compile(r"閉じる|とじる|close|×|x", re.I)
_YES = re.compile(r"OK|ダウンロード(?:する)?", re.I)
_START = re.compile(r"(?:touch|tap)(?:to|the)?(?:start|screen)|タッチしてスタート|ゲームスタート", re.I)
_LOADING = re.compile(r"通信中|読み込み中|ロード中|loading|ダウンロード中", re.I)
_TARGETS = {"transfer": TITLE, "notice": _CLOSE, "download": _YES}


class _Blocked(Unrecognized):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(_BLOCKED)


def _require(ok, reason="protected"):
    if not ok:
        raise _Blocked(reason)


def _inspect(visit, frame, before):
    """Allow inspection by stage, without predicting the model's answer from OCR."""
    visit.check()
    im = frame.image
    _require(frame.package == PACKAGE and frame.seq == visit.sequence and im.shape == (1200, 540, 3)
             and im.dtype == np.uint8 and not rectangles(im))
    lease = visit.rental.lease
    _require(lease.get("restored") is True and not lease.get("imported")
             and not visit.runner.current.get("transferStep"), "blocked")
    if before:
        _require(visit.runner.vmos_transfer is True and not lease.get("transfer_sent")
                 and not lease.get("transfer_confirmed"))
    else:
        _require(lease.get("transfer_sent") is True and lease.get("transfer_confirmed") is True, "blocked")

    try:
        rows = recognize(im)
    except Unrecognized:
        raise _Blocked("ocr_unavailable") from None
    body = "".join(clean(r["text"]) for r in rows if not TITLE.fullmatch(clean(r["text"])))
    _require(not any(p.search(body) for p in (UNSAFE, ACCOUNT, CONTEXT, DENIED, _RISK)), "risk")
    # A foreground dialog may cover only part of the loading screen.
    panels = set() if before else {name for name in _PUBLIC if seen(im, name)}
    controls = bool(panels) or any(_CLOSE.fullmatch(clean(r["text"])) or _YES.fullmatch(clean(r["text"]))
                                   for r in rows)
    # Rotating tips can mention items. Keep these frames private without inferring a purchase.
    if _MENTION.search(body):
        _require(not before and lease.get("download_sent") is True and not controls, "risk")
        return None, rows, False
    if not rows and (before or np.all(im == im[0, 0])):
        return None, rows, False
    if _LOADING.search(body) and not controls:
        return None, rows, False
    if before:
        _require(_START.search(body) and sum(bool(TITLE.fullmatch(clean(r["text"]))) for r in rows) == 1)
        actions = {"transfer"}
    else:
        downloaded = lease.get("download_sent") is True
        _require(visit.runner.vmos_download is True or downloaded, "blocked")
        actions = {"notice"} if downloaded else {"notice", "download"}
        if panels:
            _require(len(panels) == 1 and panels <= actions, "mismatch")
            actions = panels
    visit.phone.check_game()
    shown = re.findall(rb"\bmInputShown=(\S+)", visit.phone.cmd("shell", "dumpsys", "input_method"))
    _require(shown, "keyboard_unavailable")
    _require(all(v == b"false" for v in shown), "keyboard")
    visit.check()
    _require(0 <= monotonic() - frame.captured <= 8, "stale")
    return actions, rows, controls


def _ground(action, point, rows, image):
    """Require a reviewed panel or a unique matching label on both frames."""
    if action == "download":
        known = download_point(image)
    elif action == "notice" and seen(image, "notice"):
        known = BUTTONS["notice"]
    else:
        known = None
    if known:
        _require(all(abs(a-b) <= 12 for a, b in zip(known, point)), "invalid_target")
        return
    if action == "download":
        body = "".join(clean(r["text"]) for r in rows)
        _require("ダウンロード" in body and "データ" in body, "invalid_target")
    matches = [r for r in rows if r["confidence"] >= .65 and _TARGETS[action].fullmatch(clean(r["text"]))]
    _require(len(matches) == 1, "invalid_target")
    row, = matches
    x, y, w, h = (row[k] for k in ("x", "y", "w", "h"))
    _require(0 < w <= 300 and 0 < h <= 80 and x <= point[0] < x+w and y <= point[1] < y+h, "invalid_target")


_GOAL = (
    "Reach the lobby after the game confirmed account transfer. Wait for a resource download, "
    "Now Loading, a progress bar or rotating game tips, even if text is unreadable or motion pauses. "
    "Only dismiss a public notice or confirm an explicitly offered free game-data download. "
    "Never submit credentials, accept an offer or infer the player's identity."
)
_PUBLIC = {
    "notice": ("A public information notice, not an offer or account prompt.",
               "the 閉じる, とじる, Close or × button that only closes the notice"),
    "download": ("A free game-data download confirmation with a distinct Cancel option, not an app update.",
                 "the OK or ダウンロード button on that game-data dialog"),
}


class LoginSession:
    """One post-transfer step. No role memory until the first home is verified."""

    def __init__(self):
        self.frames = FrameWindow()
        self.reset()

    def reset(self):
        self.frames.clear()
        self.uncertain = False
        self.loading = None

    def read(self, visit, frame, actions, controls, deadline):
        log = getattr(visit.runner, "screen_log", None)
        safe = model_image(frame.image)
        safe[-24:] = 0
        # Only a passive wait may carry over, and only after screening the new frame.
        loading = visit.rental.lease.get("download_sent") is True and not controls
        if (loading and self.loading and 0 <= frame.captured - self.loading.at < MENU_MAX_AGE
                and _still(self.loading.image, safe, None)):
            return WAIT, "jev"
        self.loading = None
        self.frames.observe(safe, frame.seq, frame.captured)
        frames = tuple(self.frames)
        remaining = deadline - monotonic()
        _require(remaining > 0, "timeout")
        decision = read_menu(frame.image, goal=_GOAL, options={k: v for k, v in _PUBLIC.items() if k in actions},
                             history=frames, screen_log=log, timeout=min(4., remaining))
        visit.check()
        if decision.choice != "unknown":
            try:
                _validate(decision, actions)
            except _Rejected as exc:
                if log is not None:
                    log.decision(model="local", action=decision.choice, outcome="rejected",
                                 reason=exc.reason, called=False)
            else:
                self.uncertain = False
                if decision.choice == "wait" and loading:
                    self.loading = self.frames[-1]
                return decision, "jev"
        # Require an independent observation before consulting the slower model.
        if not self.uncertain:
            self.uncertain = True
            return WAIT, "jev"
        self.uncertain = False
        if log is not None:
            log.unknown("login", image=None)
        start = monotonic()
        remaining = deadline - start
        _require(remaining > 0, "timeout")
        try:
            decision = vision_agent.decide_login(frames, actions, timeout=min(30., remaining))
            _validate(decision, actions)
        except JevError as exc:
            if log is not None:
                log.decision(model=vision_agent.MODEL, action="unknown", outcome="failed", reason=exc.reason,
                             elapsed_ms=round((monotonic() - start) * 1000), called=exc.called,
                             **(frame_evidence(frames) if exc.called else {}))
            if loading and exc.reason in ("timeout", "unavailable"):
                return WAIT, "model"
            raise Unrecognized(_BLOCKED) from None
        outcome = {"stop": "stopped", "wait": "waiting"}.get(decision.choice, "proposed")
        record_decision(log, vision_agent.MODEL, decision, outcome, "risk" if decision.choice == "stop" else "",
                        monotonic() - start, True, frames)
        if decision.choice == "wait" and loading:
            self.loading = self.frames[-1]
        return decision, "model"


def _title(frame, allowed, log):
    """The public transfer link is the only pre-transfer model target."""
    safe = model_image(frame.image)
    safe[-24:] = 0
    if log is not None:
        log.unknown("transfer", image=None)
    try:
        result = choose("transfer", safe, allowed)
    except JevError as exc:
        if log is not None:
            log.decision(model=vision_agent.MODEL, action="stop", outcome="failed", reason=exc.reason,
                         elapsed_ms=0, called=getattr(exc, "called", True))
        raise Unrecognized(_BLOCKED) from None
    if log is not None:
        outcome = {"stop": "stopped", "wait": "waiting"}.get(result.choice, "proposed")
        log.decision(model=vision_agent.MODEL, action=result.choice, outcome=outcome,
                     reason="risk" if result.choice == "stop" else "", called=True,
                     confidence=result.confidence, elapsed_ms=result.elapsed_ms)
    return result, "model"


def decide(visit, frame, *, before_transfer=False, session=None, deadline=float("inf")):
    """A wait needs no button evidence. A tap always needs two independent local checks."""
    log = getattr(visit.runner, "screen_log", None)
    stage = "transfer" if before_transfer else "login"
    visit.rental.update()
    try:
        allowed, rows, controls = _inspect(visit, frame, before_transfer)
        if allowed is None:
            if session is not None:
                session.reset()
            if log is not None:
                log.known()
            return Proposal("wait")
        if before_transfer:
            result, source = _title(frame, allowed, log)
        else:
            result, source = session.read(visit, frame, allowed, controls, deadline)
        visit.check()
        _require(monotonic() < deadline, "timeout")
        if result.choice == "wait":
            return Proposal("wait")
        if result.choice == "stop":
            raise Unrecognized(_BLOCKED)
        b = result.box
        point = (round((b.left + b.right) * 270), round((b.top + b.bottom) * 600))
        _ground(result.choice, point, rows, frame.image)
        fresh = visit.capture()
        _require(fresh.seq == frame.seq + 1)
        _require(_still(frame.image, fresh.image, b), "menu_changed")
        current, targets, _ = _inspect(visit, fresh, before_transfer)
        max_age = 12 if before_transfer else MENU_MAX_AGE
        _require(current == allowed and monotonic() - frame.captured <= max_age, "stale")
        _ground(result.choice, point, targets, fresh.image)
        return Proposal(result.choice, fresh, point, source)
    except _Blocked as exc:
        # A slow capture or an OCR outage grants no input and cannot establish a risk.
        waiting = not before_transfer and (
            exc.reason in ("stale", "menu_changed")
            or visit.rental.lease.get("download_sent") is True and exc.reason in ("ocr_unavailable", "keyboard_unavailable")
        )
        if log is not None:
            if not waiting:
                log.unknown(stage, image=None)
            log.decision(model="local", action="wait" if waiting else "stop", called=False,
                         outcome="waiting" if waiting else "rejected", reason=exc.reason)
        if not waiting:
            raise
        session.reset()
        return Proposal("wait")
