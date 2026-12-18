"""Read the equipped deck and SP skills during a VMOS visit."""
from time import monotonic

from drapo.jev_screen import _gesture
from drapo.registration import Unrecognized

from .cloud_visit import live_markers
from .jev_menu import point


_PAGES = {
    "home": "The home lobby and bottom navigation are visible.",
    "cards": "The Cards menu offers deck and SP equipment management.",
    "deck": "The main deck is open with a list of equipped card slots.",
    "sp": "The SP equipment screen shows the currently equipped skill slots.",
}
_STEPS = {
    "cards": ("Open the card management menu.", "the カード button in the bottom navigation bar"),
    "deck": ("View the main deck.", "the デッキ or メインデッキ entry in the Cards menu"),
    "scroll": ("Reveal the next card slots.", "the scrollable viewport of equipped card rows"),
    "sp": ("View equipped SP skills.", "the SP装備 or SPスキル装備 entry in the Cards menu"),
    "home": ("Return to the lobby.", "the ホーム button in the bottom navigation bar"),
    "done": ("Confirm the return to the home lobby.", None),
}


def _read(visit, cue):
    deadline = monotonic() + visit.menu_max_age
    frame, visit._home_frame = visit._home_frame, None
    while monotonic() < deadline:
        if frame is None or monotonic() - frame.captured > visit.menu_max_age:
            frame = visit.capture()
        slots = set()
        if cue == "home":
            action = "done" if visit.sp is not None else "cards"
        elif cue == "cards":
            action = "sp" if 12 in visit.seen_slots else "deck"
        elif cue == "deck":
            slots = set(live_markers(frame.image))
            action = "home" if 12 in slots else "scroll"
        else:
            action = "home"
        goal, target = _STEPS[action]
        decision = visit.menu(frame, goal=goal, options={action: (_PAGES[cue], target)})
        if decision.choice != "wait":
            return frame, decision, slots
        visit.pause(1)
        frame = None
    raise Unrecognized("卡組畫面仍在切換，未完成讀取。")


def inventory(visit):
    visit.update("正在讀取主卡組和 SP", phase="inventory")
    visit.seen_slots = set()
    cue, pending = "home", None
    while True:
        frame, decision, slots = _read(visit, cue)
        if cue == "deck":
            # Each scroll must reveal at least one of the 13 slots.
            if not slots - visit.seen_slots:
                raise Unrecognized("沒有看清新的主卡位置，已停止捲動。")
            visit.seen_slots.update(slots)
            visit.deck.append(frame.image)
        elif cue == "sp":
            visit.sp = frame.image
        if pending:
            visit.memory.record(*pending, cue)

        action = decision.choice
        if action == "done":
            visit.remember(frame)
            return
        if action == "scroll":
            # Keep the slow, overlapping deck drag within the viewport Jev found.
            swipe = _gesture(frame, decision.box, "scroll")
            swipe.update(y2=max(swipe["y2"], swipe["y"] - 648), ms=1400)
            visit._act(frame, swipe, visit.menu_max_age)
            visit.pause(1.3)
        else:
            visit.tap(frame, point(decision), max_age=visit.menu_max_age)
        visit.last_action = action
        pending = cue, action
        cue = "deck" if action == "scroll" else action
