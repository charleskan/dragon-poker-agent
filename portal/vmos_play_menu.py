"""Jev proposes one VMOS menu control. Only the stream can commit a gesture."""
from dataclasses import replace
from datetime import datetime, timezone
import re
from time import monotonic

import cv2 as cv

from drapo.device import PACKAGE
from drapo.discovery import listing
from drapo.jev_prompts import _CONDITIONS
from drapo.registration import JST, recognize, title
from .cloud_vision import scene
from .menu_session import navigation_enabled
from .menus import OK, Menu, UnsafeMenu, label_box, normalize, protected_game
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
        if runs.home_verified:
            until = quest.until.astimezone(JST).strftime("%m/%d %H:%M")
            choices["event_list"] = (f"Event list with 「{quest.jp}」 ending {until} fully visible.",
                                     f"The active dungeon banner for 「{quest.jp}」 ending {until}.")
            choices["collab"] = (f"Event details for 「{quest.jp}」.", "The red ダンジョンへ entrance.")
            if not runs.returning and navigation_enabled():
                choices["scroll"] = (
                    f"Event list without 「{quest.jp}」 ending {until}, or its tier list without {quest.difficulty}. "
                    "The desired row is below the viewport and more entries follow.",
                    "Only the scrolling viewport of the event or tier list.",
                )
    else:
        choices["dungeon"] = _CONDITIONS["dungeon"]
        if runs.home_verified:
            choices["everyone"] = _CONDITIONS["everyone"]
            choices["area"] = _CONDITIONS["area"]
    if runs.home_verified:
        choices[quest.steps[-2]] = (f"The unlocked {target} row at {quest.stp} STP is fully visible.",
                                    f"The title of the unlocked {target} row, expected cost {quest.stp} STP.")
    return choices


def _contains(region, target):
    x, y, w, h = region
    return x <= target[0] < x + w and y <= target[1] < y + h


_CONTROLS = {
    "special": r"スペシャル(?:ダンジョン)?|スペダン|Special",
    "dungeon": r"(?:ノーマル|通常)?ダンジョン|ノーマル",
    "everyone": r"みんなと冒険開始!?",
    "area": r"旅立ちエリア",
}


def _navigation(name, target, quest, owned, rows):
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


def _scroll(route, image, rows, decision):
    """Scrolling must not count as picking an event or selecting a difficulty."""
    from .vmos_tiers import scroll_region
    from .vmos_visit import _event_labels

    quest = route.quest
    labels = _event_labels(image, rows, "event_list")
    events = listing(labels.clear, datetime.now(timezone.utc))
    if events and not any(title(r) for r in labels.clear):
        if any(e["title"] == quest.jp and e["until"] == quest.until.isoformat() for e in events):
            return "mismatch"
        cue = "event_list"
    else:
        cue = "difficulty"
        labels = _event_labels(image, rows, cue)
        if (not labels.event_page(cue, quest.jp) or not labels.period_matches(quest, route.selected_event)
                or any(title(r) == (quest.jp, quest.difficulty) for r in labels.clear)):
            return "mismatch"
    if not scroll_region(cue, labels.clear, decision.box):
        return "mismatch"
    route.menu_session.phase = cue
    route.menu_session.observed(cue)
    return decision


def _selected_menu(route, image, rows, name, target, cancelled):
    """Check the requested event, tier and charge independently of the prediction."""
    from .vmos_tiers import open_tiers, read_tier

    quest = route.quest
    if name in ("collab", "difficulty") and not route.selected_event and not navigation_enabled():
        return None
    if name in ("event_list", "collab"):
        from .vmos_visit import _event_labels

        labels = _event_labels(image, rows, name)
        if name == "collab" and not labels.period_matches(quest, route.selected_event):
            return None
        menu = labels.event(quest.jp, quest.until.isoformat(), quest.key)
        if menu and menu.cue == name and _contains(menu.boxes[0 if name == "event_list" else 1], target):
            return replace(menu, target=target)
        return None

    labels = route.labels(image, rows)
    if name == "difficulty" and not labels.period_matches(quest, route.selected_event):
        return None
    if name == "depart":
        menu = labels.departure(quest)
        if (menu and _contains(OK, target)
                and abs(target[0] - menu.target[0]) <= 45 and abs(target[1] - menu.target[1]) <= 24):
            return replace(menu, target=target)
        return None

    def dispute(observed):
        from .vmos_route import NavigationIncomplete

        game = getattr(route.memory, "game", None)
        if game is not None and not quest.expired() and not cancelled():
            game.dispute(quest, observed)
        raise NavigationIncomplete("關卡體力消耗與記錄不符，沒有出發。")

    def tier_price(page, heading):
        # Only the selected row is priced. Apply the same ambiguity rules as
        # discovery, excluding every price read from the full-screen OCR.
        price = read_tier(page.image, heading)
        if price:
            evidence = [r for r in page.clear if title(r)] + [price]
            tiers = open_tiers(evidence, {"title": quest.jp, "until": quest.until.isoformat()})
            if any(t["level"] == quest.difficulty for t in tiers):
                return price

    if not labels.stage_headings(quest) and any(r["text"].startswith("STP最大") for r in labels.clear):
        gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
        contrast = cv.createCLAHE(clipLimit=2).apply(gray)
        rows = recognize(cv.cvtColor(contrast, cv.COLOR_GRAY2BGR))
        labels = route.labels(image, rows)
    menu = labels.stage(quest, dispute, tier_reader=tier_price)
    if menu and _contains(menu.boxes[0], target):
        return replace(menu, target=target)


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
    rows = recognize(image)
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
        if protected_game(rows):
            raise UnsafeMenu("畫面涉及私人資料，沒有傳送畫面。")
        decision = read_menu(image, **query)
    name = decision.choice
    if name == "stop":
        raise UnsafeMenu("遊戲選單需要持有人核對，沒有操作。")
    if cancelled() or name not in options:
        return name
    if name == "scroll":
        return _scroll(route, image, rows, decision) if not quest.expired() else "mismatch"
    if not route.open_for(name) or not runs.allowed((name, {})):
        return
    target = point(decision)
    if name in ("stage", "difficulty", "depart", "event_list", "collab"):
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
