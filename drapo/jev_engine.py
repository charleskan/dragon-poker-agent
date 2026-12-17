"""Run one ordinary grassland round. Only this loop can turn a Jev box into input."""
from time import monotonic

from portal.menus import normalize
from portal.transfer_screen import rectangles
from .jev import JevError
from .jev_prompts import questions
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


def run_round(phone, client, *, identity, stop, finish, deadline, report):
    """Start after login and local binding. Return only confirmed completions."""
    phase = "home"
    plays = inputs = scrolls = misses = 0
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
    for _ in range(_MAX_REQUESTS):
        if stop.is_set():
            return 0
        if monotonic() - last_action > 100 or inputs >= _MAX_INPUTS:
            break
        checking_rewards = False
        frame = screen.capture()
        query = questions(phase)
        try:
            result = client.decide(model_image(frame.image), **query)
        except JevError as exc:
            if inputs == 0:
                raise JevUnavailableBeforeInput(f"Jev 無法判讀，未送出刷關操作。{exc}") from None
            raise Unrecognized(f"Jev 無法判讀，已停止。{exc}") from None
        if stop.is_set():
            return 0
        if monotonic() >= deadline:
            break
        choice = result.choice
        if choice not in query["criteria"] or choice == "stop":
            raise Unrecognized("畫面不符、登入中斷或有其他提示，Jev 已停止操作。")
        report(jev=choice, elapsed_ms=result.elapsed_ms, tokens=result.input_tokens, cost=result.cost)
        if choice == "wait":
            stop.wait(.45)
            continue

        # Even an absent target gets a Box. Never accept a box alone as evidence.
        if not accepted(result):
            misses += 1
            if misses >= 3:
                raise Unrecognized("Jev 未能確認畫面或操作目標，已停止。")
            stop.wait(.35)
            continue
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
        stop.wait(.4 if phase == "battle" else 1.2)
    raise Unrecognized("已達 Jev 本輪操作或等候上限，未確認返回選單。")
