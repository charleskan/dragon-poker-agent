"""Run one ordinary grassland round. Only this loop can turn a Jev box into input."""
from time import monotonic

from portal.menus import normalize
from portal.transfer_screen import rectangles
from .jev import JevError
from .jev_prompts import NOTICE_PHASES, questions
from .jev_screen import Screen
from .registration import Unrecognized


# After an acknowledged input the previous action is no longer available.
_NEXT = {
    "dungeon": "everyone", "everyone": "areas", "scroll": "areas", "area": "stage",
    "stage": "confirm", "depart": "battle", "play": "battle", "results": "return",
    "teammates": "return",
}
_MAX_REQUESTS = 120
_MAX_INPUTS = 48
_MAX_FALLBACKS = 8


class JevUnavailableBeforeInput(Unrecognized):
    """A model request failed before this round sent any gesture."""


def model_image(image):
    """Preserve the entire viewport and coordinate system. Hide system and character labels."""
    h, w = image.shape[:2]
    safe = image.copy()
    safe[:round(h * 35 / 1200)] = 0
    safe[:round(h * 71 / 1200), :round(w * 137 / 540)] = 0
    return safe


def accepted(result):
    # Never use a box without its own presence check. Require stronger evidence
    # before selecting a paid-in-stamina stage or confirming departure.
    critical = result.choice in ("stage", "depart")
    return (result.confidence >= .80 and result.probability >= .80
            and result.valid >= (.95 if critical else .90)
            and (result.choice not in _NEXT or result.box is not None and result.box.confidence >= .80))


def _fallback(image, screen, frame, *, phase, finish, screen_log, veto, notice):
    """Generic unknowns are observation-only. A verified notice can propose one close."""
    from portal.vmos_fallback import choose
    from .vision_agent import MODEL

    def record(action, outcome, *, reason="", called=False, confidence=None, elapsed_ms=0):
        if screen_log is not None:
            screen_log.decision(model=MODEL, action=action, outcome=outcome, reason=reason,
                                confidence=confidence, elapsed_ms=elapsed_ms, called=called)

    def blocked():
        if finish.is_set() or screen.stop.is_set():
            return "cancelled"
        if monotonic() >= min(screen.deadline, frame.captured + 10):
            return "stale"
        return ""

    if screen_log is not None:
        screen_log.unknown(phase, image=None if veto in ("protected", "low_confidence") else image)
    reason = veto or blocked()
    if reason:
        record("stop", "rejected", reason=reason)
        raise Unrecognized("未能核對遊戲提示，已停止。")

    can_close = notice and phase in NOTICE_PHASES
    started = monotonic()
    try:
        result = choose(phase, image, {"notice"} if can_close else set())
    except JevError as exc:
        reason = getattr(exc, "reason", "invalid")
        record("stop", "rejected" if reason == "low_confidence" else "failed",
               reason=reason, called=getattr(exc, "called", True),
               elapsed_ms=round((monotonic() - started) * 1000))
        raise Unrecognized("未能核對遊戲畫面，已停止。") from None
    metrics = dict(called=True, confidence=result.confidence, elapsed_ms=result.elapsed_ms)
    if result.choice == "wait":
        record("wait", "waiting", **metrics)
        return False
    if result.choice == "stop":
        record("stop", "stopped", reason="risk", **metrics)
        raise Unrecognized("未能確認畫面安全，已停止。")
    if not (can_close and result.choice == "notice" and result.confidence >= .90 and result.probability >= .90
            and result.valid >= .95 and result.box is not None and result.box.confidence >= .90):
        record("stop", "rejected", reason="invalid", **metrics)
        raise Unrecognized("未確認安全的操作，已停止。")
    record("notice", "proposed", **metrics)
    reason = blocked()
    if reason:
        record("notice", "rejected", reason=reason)
        return False
    try:
        sent = screen.execute(frame, result.box, "tap", check_editor=True)
    except Unrecognized:
        record("notice", "rejected", reason=blocked() or "blocked")
        raise
    record("notice", "executed" if sent else "rejected", reason="" if sent else "stale")
    return sent


def run_round(phone, client, *, identity, stop, finish, deadline, report, screen_log=None, live_frame=None,
              snapshot=None):
    """Start after login and local binding. Return only confirmed completions."""
    phase = "home"
    plays = inputs = scrolls = misses = notice_checks = 0
    consecutive_unknowns = fallbacks = 0
    notice_closed = False
    played = turn_advanced = teammates = checking_rewards = False
    last_action = monotonic()

    def guard(frame):
        # Never pass an input form to the model, even after a session interruption.
        if rectangles(normalize(frame.image)):
            raise Unrecognized("出現輸入欄，已停止，沒有傳送此畫面。")
        if (checking_rewards or phase not in ("battle", "results")) and not identity.owns(frame.image):
            raise Unrecognized("未能核對已登記角色，已停止。")
        if finish.is_set() and phase in ("home", "everyone", "areas", "stage", "confirm"):
            raise Unrecognized("已要求結束，沒有出發。")

    if identity is None:
        raise Unrecognized("未綁定遊戲角色。")
    screen = Screen(phone, stop, deadline, check_frame=guard)
    requests_left = _MAX_REQUESTS
    while requests_left:
        if stop.is_set():
            return 0
        if monotonic() - last_action > 100 or inputs >= _MAX_INPUTS:
            break
        checking_rewards = False
        frame = screen.capture()
        query = questions(phase)
        image = model_image(frame.image)
        requests_left -= 1
        try:
            result = client.decide(image, **query)
        except JevError as exc:
            if inputs == 0:
                raise JevUnavailableBeforeInput(f"Jev 無法判讀，未送出刷關操作。{exc}") from None
            raise Unrecognized(f"Jev 無法判讀，已停止。{exc}") from None
        choice = result.choice
        if choice in ("unknown", "unknown_notice"):
            report(jev=choice, elapsed_ms=result.elapsed_ms, tokens=result.input_tokens, cost=result.cost)
            notice = choice == "unknown_notice"
            veto = ""
            if choice not in query["criteria"] or result.box is not None:
                veto = "protected"
            elif not (result.confidence >= .90 and result.probability >= .90 and result.valid >= .95):
                veto = "low_confidence"
            elif notice and notice_closed:
                veto = "duplicate"
            elif (consecutive_unknowns >= 2 or fallbacks >= _MAX_FALLBACKS
                  or notice and notice_checks >= 2 or not requests_left):
                veto = "limit"
            sent = _fallback(image, screen, frame, phase=phase, finish=finish,
                             screen_log=screen_log, veto=veto, notice=notice)
            consecutive_unknowns += 1
            fallbacks += 1
            notice_checks += int(notice)
            requests_left -= 1
            if sent:
                inputs += 1
                last_action = monotonic()
                notice_closed = True
                report(page="notice", sent=True)
            stop.wait(1.2 if sent else .45)
            continue
        if stop.is_set():
            return 0
        if monotonic() >= deadline:
            break
        if choice not in query["criteria"] or choice == "stop":
            raise Unrecognized("畫面不符、登入中斷或有其他提示，Jev 已停止操作。")
        report(jev=choice, elapsed_ms=result.elapsed_ms, tokens=result.input_tokens, cost=result.cost)
        if choice == "wait":
            consecutive_unknowns = 0
            if screen_log is not None:
                screen_log.known()
            stop.wait(.45)
            continue

        # Even an absent target gets a Box. Never accept a box alone as evidence.
        if not accepted(result):
            misses += 1
            if misses >= 3:
                raise Unrecognized("Jev 未能確認畫面或操作目標，已停止。")
            stop.wait(.35)
            continue
        if screen_log is not None:
            screen_log.known()
        consecutive_unknowns = 0
        misses = 0
        if choice == "returned":
            if not screen.confirm_return(frame):
                raise Unrecognized("返回選單時畫面已改變，沒有計入本輪。")
            report(returned=True, results=1)
            return 1
        if choice == "between":
            turn_advanced |= played
            played = False
            stop.wait(.35)
            continue
        if choice == "clear":
            phase = "results"
            stop.wait(.5)
            continue
        if choice == "play" and played:
            # A second view of the hand or a loading frame does not start a new turn.
            stop.wait(.35)
            continue
        if choice == "scroll" and scrolls >= 6 or choice == "teammates" and teammates:
            raise Unrecognized("未能確認選單已更新，已停止。")
        if choice == "results":
            if not plays or (phase == "battle" and not turn_advanced) or not identity.owns(frame.image):
                raise Unrecognized("未能核對本輪出牌或結算角色。")
            # Check identity again on the last local frame before tapping Next.
            checking_rewards = True
        gesture = choice if choice in ("scroll", "play") else "tap"
        if not screen.execute(frame, result.box, gesture):
            stop.wait(.25)
            continue
        if choice == "dungeon" and snapshot is not None:
            snapshot(choice, frame.image)
        inputs += 1
        last_action = monotonic()
        phase = _NEXT[choice]
        if choice == "play":
            plays += 1
            played = True
            report(jev_play=True, sent=True, total_ms=round(1000 * (last_action - frame.captured)))
        else:
            if choice == "scroll":
                scrolls += 1
            if choice == "teammates":
                teammates = True
            if choice == "results":
                report(victory=1)
            report(page=choice, sent=True)
        if live_frame is not None and choice in ("play", "results") and not stop.is_set():
            # Reuse the masked proposal only after the fresh-frame veto and input acknowledgement.
            # Do not observe again here: every ADB capture advances the phone sequence.
            try:
                live_frame(image, frame.captured, "battle" if choice == "play" else "results")
            except Exception:
                pass  # A preview failure must not interrupt an acknowledged turn.
        stop.wait(.4 if phase == "battle" else 1.2)
    raise Unrecognized("已達 Jev 本輪操作或等候上限，未確認返回選單。")
