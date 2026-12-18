"""Jev proposes one VMOS menu control. Only the stream can commit a gesture."""
from dataclasses import replace
from time import monotonic

import cv2 as cv

from drapo.device import PACKAGE
from drapo.jev_prompts import _CONDITIONS
from drapo.registration import recognize
from .cloud_vision import scene
from .menus import OK, Menu, UnsafeMenu, normalize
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
        choices["special"] = ("Game lobby with dungeon choices.", "The Special Dungeon button.")
        if runs.home_verified:
            choices["event_list"] = ("List of dated events.", f"The active dungeon banner for 「{quest.jp}」.")
            choices["collab"] = (f"Event details for 「{quest.jp}」.", "The red ダンジョンへ entrance.")
    else:
        choices["dungeon"] = _CONDITIONS["dungeon"]
        if runs.home_verified:
            choices["everyone"] = _CONDITIONS["everyone"]
            choices["area"] = _CONDITIONS["area"]
    if runs.home_verified:
        choices[quest.steps[-2]] = ("Dungeon list with unlocked rows and STP costs.",
                                    f"The title of the unlocked {target} row, expected cost {quest.stp} STP.")
    return choices


def _navigation(name, target, quest, owned):
    # These regions constrain the proposal and are rechecked on fresh frames.
    # They cannot independently identify a screen or create a candidate.
    if name in ("results", "teammates"):
        expected = (("teammates",) if name == "results" else ()) + ("home", *quest.steps[1:-1])
        region = (140, 1070, 260, 80)
        action = "next"
    else:
        region = {
            "special": (175, 902, 193, 95), "dungeon": (4, 902, 167, 95),
            "everyone": (72, 253, 396, 104), "area": (264, max(240, min(target[1]-40, 1000)), 265, 80),
        }[name]
        action = quest.steps[quest.steps.index(name) + 1]
        expected = (action,)
        if name == quest.steps[0]:
            name, action = "home", name
    x, y, w, h = region
    if x <= target[0] < x + w and y <= target[1] < y + h:
        return Menu(name, action, target, (region,), expected, quest.key, owned)


def _selected_menu(route, image, name, target, cancelled):
    """Check the requested event, tier and charge independently of the prediction."""
    quest = route.quest
    if name in ("event_list", "collab"):
        from .vmos_visit import _event_labels

        labels = _event_labels(image, recognize(image), name)
        if name == "collab" and not labels.event_page(name, quest.jp):
            return None
        menu = labels.event(quest.jp, quest.until.isoformat(), quest.key)
        if (menu and menu.cue == name and abs(target[0] - menu.target[0]) <= 160
                and abs(target[1] - menu.target[1]) <= (44 if name == "event_list" else 25)):
            return replace(menu, target=target)
        return None

    labels = route.labels(image, recognize(image))
    if name == "depart":
        menu = labels.departure(quest)
        x, y, w, h = OK
        if (menu and x <= target[0] < x+w and y <= target[1] < y+h
                and abs(target[0] - menu.target[0]) <= 45 and abs(target[1] - menu.target[1]) <= 24):
            return replace(menu, target=target)
        return None

    def dispute(observed):
        from .vmos_route import NavigationIncomplete

        game = getattr(route.memory, "game", None)
        if game is not None and not quest.expired() and not cancelled():
            game.dispute(quest, observed)
        raise NavigationIncomplete("關卡體力消耗與記錄不符，沒有出發。")

    menu = labels.stage(quest, dispute)
    if not menu and labels.fragments(quest):
        gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
        contrast = cv.createCLAHE(clipLimit=2).apply(gray)
        rows = recognize(cv.cvtColor(contrast, cv.COLOR_GRAY2BGR))
        menu = route.labels(image, rows).stage(quest, dispute)
    if menu and 266 <= target[0] < 536 and abs(target[1] - menu.target[1]) <= 40:
        # Include the digits themselves. A changed price can be invisible to
        # a mean difference taken across an entire row.
        y = menu.boxes[-1][1] + 8
        digits = (358, y + 49, 22, 20) if quest.event else (352, y + 49, 44, 32)
        return replace(menu, target=target, boxes=(*menu.boxes, digits))


def probe(route, frame, runs, victory, verify, cancelled):
    from .jev_menu import point, read_menu

    route.candidate = None
    if (frame.package != PACKAGE or (frame.width, frame.height) != (1080, 2400)
            or not route.identity or cancelled() or runs.in_battle and not victory):
        return
    image = normalize(frame.image)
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
    decision = read_menu(image, goal="Identify the next control for the selected dungeon run.",
                         options=options, last_action=route.last_action, screen_log=route.screen_log)
    name = decision.choice
    if name == "stop":
        raise UnsafeMenu("遊戲選單需要持有人核對，沒有操作。")
    if cancelled() or name not in options:
        return name
    if not route.open_for(name) or not runs.allowed((name, {})):
        return
    target = point(decision)
    if name in ("stage", "difficulty", "depart", "event_list", "collab"):
        menu = _selected_menu(route, image, name, target, cancelled)
    else:
        menu = _navigation(name, target, route.quest, owned)
    if not menu:
        return "unknown"
    if cancelled():
        return
    crops = menu.crops(image)
    proof = Evidence(scope_for(route.identity, route.quest.key), menu.cue, menu.action, menu.expected,
                     embedding(crops), route.quest.until)
    route.candidate = menu, crops, (name, menu.tap(frame)), proof, monotonic(), scene(image)
