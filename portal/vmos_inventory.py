"""Read equipped cards and SP using the slots still missing from this visit."""
from time import monotonic

from drapo.jev_screen import _gesture, _still
from drapo.registration import Unrecognized

from .cloud_visit import live_markers
from .game import active_tab
from .jev_menu import point
from .menu_session import STEP_LIMIT, _masked, navigation_enabled


_SLOTS = frozenset(range(13))
_LOBBY = "The game home lobby, even when Special is grey or still loading."
_DECK = "The main deck is open with a list of equipped card slots."
_SP = "The SP equipment screen shows the currently equipped skill slots."
_TARGETS = {
    "deck": "the デッキ or メインデッキ entry to view the equipped deck",
    "sp": "the SP装備 or SPスキル装備 entry to view equipped skills",
    "home": "the ホーム button in the bottom navigation bar",
}
_DESTINATIONS = {
    "cards": {"cards", "deck", "sp"},
    "scroll": {"deck"},
}


def _options(need_deck, need_sp, page):
    """Offer a direct shortcut when available; a trip through Home is optional."""
    if page == "deck" and need_deck:
        return {"scroll": (_DECK, "the scrollable viewport of equipped card rows")}
    if page:
        scene = _DECK if page == "deck" else _SP
        if not navigation_enabled() or not (need_deck or need_sp):
            return {"home": (scene, _TARGETS["home"])}
        other = "deck" if need_deck else "sp"
        return {
            other: (f"{scene} A direct shortcut to {_TARGETS[other]} is visible.", _TARGETS[other]),
            "home": (f"{scene} No shortcut to {_TARGETS[other]} is visible.", _TARGETS["home"]),
        }
    if not need_deck and not need_sp:
        return {"done": (_LOBBY, None)}
    choices = {"cards": (_LOBBY, "the カード button in the bottom navigation bar")}
    if need_deck:
        choices["deck"] = ("A card menu offers a main deck entry.", _TARGETS["deck"])
    if need_sp and (not need_deck or navigation_enabled()):
        scene = "A card menu offers an SP equipment entry."
        if need_deck:
            scene += " No main deck entry is visible here."
        choices["sp"] = (scene, _TARGETS["sp"])
    return choices


def _confirm(visit, frame, decision, page, slots):
    """Only a fresh, unchanged player screen can confirm the target and equipment."""
    fresh = visit.capture()
    visit._check_menu(fresh)
    _masked(fresh.image)
    if not _still(frame.image, fresh.image, decision.box):
        raise Unrecognized("裝備畫面已變更，沒有操作。")
    if page and active_tab(frame.image, sp=page == "sp") != active_tab(fresh.image, sp=page == "sp"):
        raise Unrecognized("裝備編號已改變，沒有操作。")
    if slots and slots != set(live_markers(fresh.image)):
        raise Unrecognized("卡組仍在捲動，沒有操作。")
    return fresh


def _scroll(visit, frame, decision, backwards, max_age):
    # Keep the slow, overlapping drag inside the viewport Jev verified.
    swipe = _gesture(frame, decision.box, "scroll")
    swipe.update(y2=max(swipe["y2"], swipe["y"] - 648), ms=1400)
    if backwards:
        swipe["y"], swipe["y2"] = swipe["y2"], swipe["y"]
    visit._act(frame, swipe, max_age)
    visit.pause(1.3)


def inventory(visit):
    visit.update("正在讀取主卡組和 SP", phase="inventory")
    visit.seen_slots = set()
    frame, visit._home_frame = visit._home_frame, None
    pending = None
    sent = set()
    deadline = monotonic() + STEP_LIMIT
    while monotonic() < deadline:
        if frame is None or monotonic() - frame.captured > visit.menu_max_age:
            frame = visit.capture()
        slots = set(live_markers(frame.image))
        page = "deck" if slots else None
        if not page and active_tab(frame.image, sp=True):
            page = "sp"
        missing = _SLOTS - visit.seen_slots - slots
        need_sp = visit.sp is None and page != "sp"
        goals = (["main deck"] if missing else []) + (["SP skills"] if need_sp else [])
        goal = "View the equipped " + " and ".join(goals) + "." if goals else "Return to the home lobby."
        options = _options(bool(missing), need_sp, page)
        decision = visit.menu(frame, goal=goal + " Do not change equipment.", options=options)
        if monotonic() >= deadline:
            break
        action = decision.choice
        if action == "wait":
            if visit.menu_session.pending:
                # A recovery gesture intervened. Its outcome belongs to the session.
                pending = None
            visit.pause(min(1 + visit.menu_session.duplicates // 3, 3))
            frame = None
            continue

        # The second observation can veto a target but cannot renew its validity.
        expires = min(deadline, frame.captured + visit.menu_max_age)
        frame = _confirm(visit, frame, decision, page, slots)
        if monotonic() >= expires:
            raise Unrecognized("核對裝備畫面逾時，沒有操作。")
        cue = page or ("home" if action in ("cards", "done") else "cards")
        if page == "deck":
            if visit.deck and active_tab(frame.image) != active_tab(visit.deck[0]):
                raise Unrecognized("主卡組編號已改變，未完成讀取。")
            if not slots - visit.seen_slots:
                raise Unrecognized("沒有看清新的主卡位置，已停止捲動。")
            visit.seen_slots.update(slots)
            visit.deck.append(frame.image)
            sent.clear()
        elif page == "sp" and visit.sp is None:
            visit.sp = frame.image
            sent.clear()

        visit.menu_session.observed(cue)
        if pending:
            source, previous = pending
            if cue in _DESTINATIONS.get(previous, (previous,)):
                visit.memory.record(source, previous, cue)
                deadline = monotonic() + STEP_LIMIT
        if action == "done":
            visit.remember(frame)
            return
        if (cue, action) in sent:
            raise Unrecognized("裝備選單未切換，沒有重送操作。")
        max_age = expires - frame.captured
        if action == "scroll":
            _scroll(visit, frame, decision, min(missing) < min(slots), max_age)
        else:
            visit.tap(frame, point(decision), max_age=max_age)
        visit.menu_session.progress()
        visit.last_action = action
        pending = cue, action
        sent.add(pending)
        frame = None
    raise Unrecognized("卡組畫面仍在切換，未完成讀取。")
