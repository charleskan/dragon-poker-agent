"""Jev navigates the Special menus. Only locally read event data can create a quest."""
from datetime import datetime, timezone
from time import monotonic

from drapo.discovery import candidate, dungeon_entrance, listing, locked, snapshot
from drapo.registration import Unrecognized, extract_open, recognize, title
from .cloud_vision import event_key
from .identity import NAME
from .jev_menu import point
from .vmos_tiers import FIRST_TIER


_PAGES = {
    "event_list": "The Special dungeon event list with visible event banners.",
    "collab": "The selected event's detail page.",
    "difficulty": "The selected dungeon's list of difficulty levels.",
}
_PARTIAL = "部分活動的難度仍待核對。"
_HOME = ("home", "The ホーム button in the bottom navigation bar.", None)


def _banner(items, remaining):
    """Revisiting the list can change positions, never the identity of a requested event."""
    for original in remaining:
        for item in items:
            if (item["title"] == original["title"] and item["until"] == original["until"]
                    and candidate(items, item)):
                y = item["y"]
                target = f"The event banner directly above the date line at {round(y/12)}% of the screen height."
                return original, ("collab", target, (90, y-145, 450, y-20))
    return None, _HOME


def _entrance(image, rows):
    try:
        _, y = dungeon_entrance(image, rows)
    except Unrecognized:
        return _HOME
    return ("difficulty", "The red ダンジョンへ entrance on the event details page.", (90, y-25, 450, y+25))


def _page(visit, cue, remaining, item):
    from .vmos_visit import _event_labels

    visit.scan_stage = cue
    deadline = monotonic() + visit.menu_max_age
    while monotonic() < deadline:
        frame = visit.capture()
        labels = _event_labels(frame.image, recognize(frame.image), cue)
        items = None
        route = None
        if cue == "event_list":
            items = listing(labels.clear, datetime.now(timezone.utc))
            if items:
                item, route = _banner(items, items if remaining is None else remaining)
        elif labels.event_page(cue, item["title"]):
            route = _entrance(frame.image, labels.clear) if cue == "collab" else _HOME

        # On a transition there may be no readable metadata. Never offer a tap
        # for such a frame, even if the model can already identify the page.
        action, target, bounds = route or ("observe", None, None)
        decision = visit.menu(frame, phase=cue, goal="Inspect this event without selecting a level or departing.",
                              options={action: (_PAGES[cue], target)})
        if decision.choice == "wait":
            visit.pause(1)
            continue
        if not route or decision.choice != action:
            raise Unrecognized("未能核對活動選單或首頁按鈕。")
        visit._confirm_event_step(cue)
        return frame, labels.clear, items, item, decision, bounds
    raise Unrecognized("等候活動選單逾時。")


def _levels(visit, item, images, rows):
    found = {}
    now = datetime.now(timezone.utc)
    expected = [m for row in rows[-1] if (m := title(row)) and m[0] == item["title"]]
    for match in expected:
        try:
            data, _ = extract_open(images, rows, now, NAME, *match, tier_offset=visit.tier_offset)
        except Unrecognized:
            continue
        if data["until"] == item["until"]:
            data.pop("regions")
            found[event_key(data)] = data
    if found and len(found) < len(expected):
        visit.scan_error = _PARTIAL
        visit._scan_failure("incomplete_tiers")
    item.update(levels=list(found), locked=locked(rows[-1]), status="ready" if found else "unverified")
    return found


def _move(visit, cue, frame, item, decision, bounds):
    action = decision.choice
    if action == "home":
        visit.scan_stage = "return_home"
    x, y = point(decision)
    # Never let a misplaced Home proposal select an open or unread difficulty.
    if bounds:
        left, top, right, bottom = bounds
        matched = left <= x < right and top <= y < bottom
    else:
        matched = not (cue == "difficulty" and x >= 265 and 256 <= y < FIRST_TIER + 6*115)
    if not matched:
        raise Unrecognized("模型與本地選單核對結果不一致，沒有送出操作。")
    expires = None if action == "home" else datetime.fromisoformat(item["until"])
    visit.tap(frame, (x, y), max_age=visit.menu_max_age, until=expires)
    visit._event_step = (cue, action, action)
    visit.last_action = action
    if action == "home":
        visit.confirm_return()
        visit.scan_home = True


def scan(visit):
    visit.scan_error, visit.scan_stage, visit.scan_home = "", "home", False
    visit.update("正在核對活動清單", phase="inventory")
    results, events, remaining = [], {}, None
    for _ in range(4):
        visit.scan_stage, visit.scan_home = "home", False
        visit.open_special()
        images, rows, item = [], [], None
        for cue in ("event_list", "collab", "difficulty"):
            frame, labels, items, item, decision, bounds = _page(visit, cue, remaining, item)
            images.append(frame.image)
            rows.append(labels)
            action = decision.choice
            if cue == "event_list":
                if not results:
                    results = items
                    remaining = [i for i in results if candidate(results, i)]
                    visit.update(f"已讀取 {len(results)} 個活動。")
                while remaining:
                    original = remaining.pop(0)
                    if original is item:
                        break
                    original["status"] = "unverified"
                    visit._scan_failure("menu_unverified")
            elif cue == "difficulty":
                events.update(_levels(visit, item, images, rows))
            elif action == "home":
                item["status"] = "unverified"

            # Preserve confirmed results even when a later input or return fails.
            visit.activities = {**snapshot(results), "events": events.copy()}
            if item and item["status"] == "unverified":
                visit._scan_failure("incomplete_tiers")
            _move(visit, cue, frame, item, decision, bounds)
            if action == "home":
                break
        if not remaining:
            break
    visit.scan_stage = "done"
    if any(i["status"] in ("pending", "unverified") for i in results):
        visit.scan_error = _PARTIAL
