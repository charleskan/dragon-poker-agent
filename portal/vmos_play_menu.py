"""Jev and Gemini propose VMOS controls. The stream commits each input."""
from dataclasses import replace
import re
from time import monotonic

import cv2 as cv

from drapo.device import PACKAGE
from drapo.jev_prompts import _CONDITIONS
from drapo.registration import JST
from .cloud_vision import scene
from .menu_session import NavigationIncomplete, menu_rows
from .menus import OK, Labels, Menu, UnsafeMenu, label_box, normalize
from .visual_memory import Evidence, embedding, scope_for


def _options(quest, runs):
    if runs.in_battle:
        return {"results": _CONDITIONS["results"]}
    target = f"「{quest.jp}」 {quest.difficulty}"
    if runs.permit:
        if quest.key == "grass":
            return {"depart": _CONDITIONS["depart"]}
        return {"depart": (f"Departure for {target} with Cancel, Deck and OK. No purchase, revival or refill.",
                           "The departure OK beside Deck, never a generic dialog.")}
    choices = {}
    if runs.returning:
        choices["teammates"] = _CONDITIONS["teammates"]
    if quest.event:
        choices["special"] = ("Game lobby with an enabled Special dungeon button.",
                              "The Special Dungeon button. Wait while grey or loading.")
    else:
        choices["dungeon"] = _CONDITIONS["dungeon"]
        if runs.home_verified:
            choices["everyone"] = _CONDITIONS["everyone"]
            choices["area"] = _CONDITIONS["area"]
    if runs.home_verified and not quest.event:
        choices[quest.steps[-2]] = (f"The unlocked {target} row at {quest.stp} STP is fully visible.",
                                    f"The title of the unlocked {target} row, expected cost {quest.stp} STP.")
    return choices


def _contains(region, target):
    x, y, w, h = region
    return x <= target[0] < x + w and y <= target[1] < y + h


_CONTROLS = {
    "dungeon": r"(?:ノーマル|通常)?ダンジョン|ノーマル",
    "everyone": r"みんなと冒険開始!?",
    "area": r"旅立ちエリア",
}


def _around(target):
    x, y = target
    return (min(max(x-60, 0), 420), min(max(y-30, 96), 1090), 120, 60)


def _navigation(name, target, quest, owned, rows):
    if name == "special":
        return Menu("home", name, target, (_around(target),), ("event_list",), quest.key, owned)
    # These regions constrain the proposal and are rechecked on fresh frames.
    # They cannot independently identify a screen or create a candidate.
    if name in ("results", "teammates"):
        expected = (("teammates",) if name == "results" else ()) + ("home", *quest.steps[1:-1])
        region = (140, 1070, 260, 80)
        action = "next"
    else:
        region = {
            "dungeon": (4, 902, 167, 95),
            "everyone": (72, 253, 396, 104), "area": (264, max(240, min(target[1]-40, 1000)), 265, 80),
        }[name]
        # A moved button needs a unique local label at its current location.
        matches = [r for r in rows if r["confidence"] >= .5 and 96 <= r["y"] < 1080
                   and re.fullmatch(_CONTROLS[name], r["text"], re.I)]
        if matches:
            if len(matches) != 1:
                return None
            region = label_box(matches[0], 16)
        action = quest.steps[quest.steps.index(name) + 1]
        expected = (action,)
        if name == quest.steps[0]:
            name, action = "home", name
    if _contains(region, target):
        return Menu(name, action, target, (region,), expected, quest.key, owned)


def _selected_menu(route, image, rows, name, target, cancelled):
    quest = route.quest
    labels = Labels(image, rows)
    if name == "depart":
        menu = labels.departure(quest)
        if (menu and _contains(OK, target)
                and abs(target[0] - menu.target[0]) <= 45 and abs(target[1] - menu.target[1]) <= 24):
            return replace(menu, target=target)
        return None

    def dispute(observed):
        game = getattr(route.memory, "game", None)
        if game is not None and not quest.expired() and not cancelled():
            game.dispute(quest, observed)
        raise NavigationIncomplete("關卡體力消耗與記錄不符，沒有出發。")

    if not labels.stage_headings(quest) and any(r["text"].startswith("STP最大") for r in labels.clear):
        gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
        contrast = cv.createCLAHE(clipLimit=2).apply(gray)
        rows = menu_rows(cv.cvtColor(contrast, cv.COLOR_GRAY2BGR))
        labels = Labels(image, rows)
    menu = labels.stage(quest, dispute)
    if menu and _contains(menu.boxes[0], target):
        return replace(menu, target=target)


def _agent(route, frame, runs, image):
    quest = route.quest
    phase = "loadout" if runs.permit else "event_run"
    goal = f"Selected dungeon {quest.jp!r}, difficulty {quest.difficulty!r}, {quest.stp} STP. "
    if quest.event:
        goal += f"Event ends {quest.until.astimezone(JST).isoformat()}. "
    if runs.permit:
        groups = route.loadout or {}
        goal += (f"On the departure popup use main deck group {groups.get('deckGroup', 'unchanged')} "
                 f"and SP equipment group {groups.get('spGroup', 'unchanged')}. "
                 "Use the group selectors as needed, never edit individual cards or skills. "
                 "Once the target and requested groups match, call confirm_departure on its OK. "
                 "If unavailable, stop. Do not tap OK directly.")
    else:
        goal += ("Find this event and difficulty. Call select_level with the unlocked row's position "
                 "and actual displayed STP. Never tap a difficulty directly. Stop if locked or unavailable.")
    session = route.menu_session
    decision = session.read(image, goal=goal, options={}, seq=getattr(frame, "number", frame.seq),
                            at=frame.captured, phase=phase, rows=[], reader=None, memory=route.memory,
                            screen_log=route.screen_log, deadline=getattr(route, "menu_deadline", None))
    return decision.choice


def propose(route, frame, runs, decision):
    """Pass the agent's selection to the same stream transaction as any other stage or departure."""
    quest = route.quest
    stage = decision.choice == "select_level"
    name = quest.steps[-2] if stage else "depart"
    if not route.agent_menu(runs) or stage == runs.permit or not runs.allowed((name, {})) or quest.expired():
        return
    if stage and decision.stp != quest.stp:
        if route.memory.game:
            route.memory.game.dispute(quest, decision.stp)
        raise NavigationIncomplete("關卡體力消耗與記錄不符，沒有出發。")
    action = decision.gesture()
    x, y = action["x"], action["y"]
    menu = Menu(name, "depart" if stage else "confirm", (x, y), (_around((x, y)),),
                ("depart",) if stage else ("hand",), quest.key, owns=False)
    image = normalize(frame.image)
    crops = menu.crops(image)
    proof = Evidence(scope_for(route.identity, quest.key), name, menu.action, menu.expected,
                     embedding(crops), quest.until)
    route.candidate = menu, crops, (name, menu.tap(frame)), proof, monotonic(), scene(image)


def probe(route, frame, runs, victory, verify, cancelled):
    from .jev_menu import point, read_menu

    route.candidate = None
    if (frame.package != PACKAGE or (frame.width, frame.height) != (1080, 2400)
            or not route.identity or cancelled() or runs.in_battle and not victory):
        return
    image = normalize(frame.image)
    if route.agent_menu(runs):
        verify()
        if not cancelled():
            return _agent(route, frame, runs, image)
        return
    owned = route.identity.owns(image)
    options = _options(route.quest, runs)
    if not owned:
        # Some party summaries and event rewards hide the character strip.
        options = {k: v for k, v in options.items() if k == "teammates" or k == "results" and route.quest.event}
    if not options:
        return
    verify()
    if cancelled():
        return
    quest = route.quest
    if runs.in_battle or runs.returning:
        goal = "Check the victory rewards or identify the return to a dungeon menu."
    elif runs.permit:
        goal = f"Confirm only the selected 「{quest.jp}」 {quest.difficulty}, {quest.stp} STP."
    elif not runs.home_verified:
        goal = "Reach the home lobby and finish there before entering a dungeon."
    else:
        goal = (f"Find the list showing 「{quest.jp}」 {quest.difficulty}, {quest.stp} STP. "
                "Finish with the row visible. Do not select a stage or depart.")
    query = dict(goal=goal, options=options, last_action=route.last_action, screen_log=route.screen_log)
    rows = [] if quest.event else menu_rows(image)
    if cancelled():
        return
    active_menu = owned and not (runs.in_battle or runs.permit or runs.returning)
    if active_menu:
        decision = route.menu_session.read(
            image, **query, seq=getattr(frame, "number", frame.seq), at=frame.captured, rows=rows,
            event={"title": quest.jp, "until": quest.until.isoformat()} if quest.event else None,
            phase="menu" if runs.home_verified else "home", memory=route.memory, reader=read_menu,
            deadline=getattr(route, "menu_deadline", None))
    else:
        decision = read_menu(image, **query)
    name = decision.choice
    if name == "stop":
        raise UnsafeMenu("遊戲選單需要持有人核對，沒有操作。")
    if cancelled() or name not in options:
        return name
    if not route.open_for(name) or not runs.allowed((name, {})):
        return
    target = point(decision)
    if name in ("stage", "depart"):
        menu = _selected_menu(route, image, rows, name, target, cancelled)
    else:
        menu = _navigation(name, target, quest, owned, rows)
    if not menu:
        return "mismatch"
    if cancelled():
        return
    crops = menu.crops(image)
    if active_menu:
        route.menu_session.observed(menu.cue)
    proof = Evidence(scope_for(route.identity, route.quest.key), menu.cue, menu.action, menu.expected,
                     embedding(crops), route.quest.until)
    route.candidate = menu, crops, (name, menu.tap(frame)), proof, monotonic(), scene(image)
