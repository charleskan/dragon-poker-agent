"""Read the current Special catalogue. A scan can never select a tier or depart."""
from dataclasses import dataclass
from datetime import datetime, timezone
from time import monotonic

from drapo.device import Frame
from drapo.discovery import ENTRANCE, candidate, detail_controls, listing, locked, snapshot
from drapo.jev_screen import _still
from drapo.registration import DATE, Unrecognized, active_period, recognize, title
from .cloud_vision import event_key
from .jev_menu import point
from .menu_session import STEP_LIMIT, navigation_enabled
from .vmos_tiers import open_tiers, scroll_region
from .vmos_unknown import has_category


_PAGES = {
    "event_list": "The Special dungeon event list with visible event banners.",
    "collab": "The selected event's detail page.",
    "difficulty": "The selected dungeon's list of difficulty levels.",
}
_PARTIAL = "部分活動的難度仍待核對。"
_HOME = "the ホーム button in the bottom navigation bar"


def _key(item):
    return item["title"], item["until"]


@dataclass
class _Page:
    frame: Frame
    cue: str
    rows: list
    banners: tuple = ()
    entrance: dict | None = None

    def contents(self):
        """Overlapping scrolls or reordering do not create new events or tiers."""
        if self.cue == "event_list":
            return frozenset(map(_key, self.banners))
        return frozenset(t for row in self.rows if (t := title(row))) | set(locked(self.rows))


def _read(frame, raw, item):
    from .vmos_visit import _event_labels

    now = datetime.now(timezone.utc)
    if item is None:
        rows = _event_labels(frame.image, raw, "event_list").clear
        banners = listing(rows, now)
        if not any(b["until"] for b in banners) and has_category(rows):
            return _Page(frame, "", rows)
        return _Page(frame, "event_list" if banners else "", rows, tuple(banners))

    # A dated banner may lead straight to the tier list. Never substitute a
    # similarly named dungeon or a different edition of this event.
    if (datetime.fromisoformat(item["until"]) <= now or
            any(active_period(r["text"], now).isoformat() != item["until"]
                for r in raw if r["confidence"] >= .5 and DATE.search(r["text"]))):
        raise Unrecognized("活動日期已變更或已截止。")
    detail = _event_labels(frame.image, raw, "collab")
    if any(ENTRANCE.fullmatch(r["text"]) for r in detail.clear):
        _, button = detail_controls(frame.image, detail.clear, item["title"])
        return _Page(frame, "collab", detail.clear, entrance=button)
    if has_category(detail.clear) and not any(title(r) for r in detail.clear):
        return _Page(frame, "", detail.clear)
    tiers = _event_labels(frame.image, raw, "difficulty")
    if tiers.event_page("difficulty", item["title"]):
        return _Page(frame, "difficulty", tiers.clear)
    if detail.event_page("collab", item["title"]):
        return _Page(frame, "difficulty" if locked(tiers.clear) else "collab", tiers.clear)
    return _Page(frame, "", tiers.clear)


def _options(page, target, more):
    if not page.cue:
        return {"observe": ("A fully loaded dated list or dungeon page. An intermediate category is unknown.", None)}
    description = _PAGES[page.cue]
    choices = {}
    if more and navigation_enabled() and page.cue in ("event_list", "difficulty"):
        choices["scroll"] = (description + " More rows are visible below the fold or a scrollbar indicates more.",
                             "the scrollable viewport of this list, excluding the fixed navigation bars")
        description += " The list ends here, with no evidence of more rows below."
    if target:
        label = f"the event banner directly above the date at {round(target['y']/12)}% screen height"
        choices["collab"] = (description, label)
    elif page.entrance:
        choices["difficulty"] = (description, "the red ダンジョンへ entrance")
    else:
        choices["home"] = (description, _HOME)
    return choices


def _next(visit, item, catalogue, discovering, seen):
    deadline = monotonic() + STEP_LIMIT
    category = None
    while monotonic() < deadline:
        frame = visit.capture()
        raw = recognize(frame.image)
        page = _read(frame, raw, item)
        if page.cue:
            visit.scan_stage = page.cue
        # Closing a notice can expose a second unfamiliar menu. Confirm
        # this intermediate destination without granting a button press.
        if not page.cue and visit.last_action == "notice" and has_category(page.rows):
            if category is not None and _still(category, frame.image, None):
                visit._check_menu(frame)
                visit.menu_session.observed("category")
            category = frame.image
        else:
            category = None
        if page.cue == "collab" and visit.last_action == "difficulty":
            # The previous entrance press was acknowledged. Never repeat it.
            visit.pause(1)
            continue
        if page.cue == "difficulty" and not navigation_enabled() and visit.last_action != "difficulty":
            raise Unrecognized("未能核對活動詳情頁。")

        target = next((b for b in page.banners if candidate(page.banners, b) and
                       (discovering or _key(b) in catalogue and catalogue[_key(b)]["status"] == "pending")), None)
        more = bool(page.contents() - seen) and (discovering or target is None)
        options = _options(page, target, more)
        goal = ("Inspect the selected event's difficulties." if item else "Inspect all dated Special banners.")
        decision = visit.menu(frame, phase=visit.scan_stage, rows=raw, options=options, event=item or target,
                              goal=goal + " Never select a level or depart.")
        if decision.choice == "wait":
            if visit.menu_session.pending:
                visit._event_step = None  # Recovery intervened in the original transition.
            visit.pause(min(1 + visit.menu_session.duplicates // 3, 3))
            continue
        if not page.cue or decision.choice not in options:
            raise Unrecognized("未能核對活動選單或首頁按鈕。")

        # Re-read the same page after the response. Only this new frame can
        # authorize the gesture. Its prices also supply an independent reading.
        fresh = visit.capture()
        visit._check_menu(fresh)
        verified = _read(fresh, recognize(fresh.image), item)
        if (monotonic() >= deadline or monotonic() - frame.captured > visit.menu_max_age or
                verified.cue != page.cue or verified.contents() != page.contents() or
                not _still(frame.image, fresh.image, decision.box)):
            raise Unrecognized("選單已變更，沒有繼續操作。")
        return page, verified, target, decision
    raise Unrecognized("等候活動選單逾時。")


def _levels(visit, item, first, latest, events):
    """Merge overlapping windows by difficulty, not by a row number or price."""
    left = {d["level"]: d for d in open_tiers(first.rows, item)}
    right = {d["level"]: d for d in open_tiers(latest.rows, item)}
    known = {events[k]["level"]: k for k in item["levels"]}
    for level in dict.fromkeys(t[1] for row in latest.rows if (t := title(row)) and t[0] == item["title"]):
        previous = known.get(level)
        costs = {d[level]["cost"] for d in (left, right) if level in d}
        if previous:
            costs.add(events[previous]["cost"])
        if len(costs) > 1:
            item.setdefault("conflicts", set()).add(level)
            if previous:
                item["levels"].remove(previous)
                events.pop(previous)
        if level in item.get("conflicts", ()) or level not in left or level not in right:
            visit.scan_error = _PARTIAL
            visit._scan_failure("incomplete_tiers")
        elif not previous:
            key = event_key(right[level])
            events[key] = right[level]
            item["levels"].append(key)
    item["locked"] = sorted(set(item["locked"]) | set(locked(first.rows)).intersection(locked(latest.rows)))
    item["status"] = "ready" if item["levels"] else "unverified"


def _matches(page, decision, item):
    """A scan may tap only an identified banner, its entrance or Home."""
    if decision.choice == "scroll":
        return scroll_region(page.cue, page.rows, decision.box)
    x, y = point(decision)

    def inside(row):
        return row["x"] <= x < row["x"] + row["w"] and row["y"] <= y < row["y"] + row["h"]

    if decision.choice == "home":
        labels = [row for row in page.rows if row["text"] in ("ホーム", "HOME")]
        if labels:
            return len(labels) == 1 and inside(labels[0])
        return y >= 1060 and all(y > row["y"] + 78 for row in page.rows if title(row))
    if decision.choice == "collab":
        for banner in page.banners:
            if _key(banner) == _key(item) and candidate(page.banners, banner):
                left, top, right, bottom = banner["bounds"]
                return left <= x < right and top <= y < bottom
        return False
    return page.entrance and inside(page.entrance)


def _move(visit, first, latest, item, decision):
    cue, action = latest.cue, decision.choice
    if not all(_matches(page, decision, item) for page in (first, latest)):
        raise Unrecognized("模型與本地選單核對結果不一致，沒有送出操作。")
    # A fresh veto frame does not extend the lifetime of Jev's point.
    age = visit.menu_max_age - (latest.frame.captured - first.frame.captured)
    expires = datetime.fromisoformat(item["until"]) if item and action != "home" else None
    if action == "scroll":
        visit.drag(latest.frame, decision, max_age=age, until=expires)
    else:
        if action == "home":
            visit.scan_stage = "return_home"
        visit.tap(latest.frame, point(decision), max_age=age, until=expires)
    visit._event_step = (cue, action, cue if action == "scroll" else action)
    visit.menu_session.progress()
    visit.last_action = action
    if action == "home":
        visit.confirm_return()
        visit.scan_home = True


def scan(visit):
    visit.scan_error, visit.scan_stage, visit.scan_home = "", "home", False
    visit.update("正在核對活動清單", phase="inventory")
    catalogue, events = {}, {}
    while not catalogue or any(b["status"] == "pending" for b in catalogue.values()):
        visit.scan_stage, visit.scan_home = "home", False
        visit.open_special()
        visit.scan_stage = "event_list"
        discovering, item, seen = not catalogue, None, set()
        while not visit.scan_home:
            first, page, target, decision = _next(visit, item, catalogue, discovering, seen)
            if visit.last_action == "scroll" and not page.contents() - seen:
                # An unchanged list is not evidence that a swipe succeeded.
                visit._event_step = None
                visit.scan_error = _PARTIAL
                visit._scan_failure("no_progress")
            else:
                visit.menu_session.observed(page.cue)
            if page.cue == "difficulty" and visit._event_step == ("event_list", "collab", "collab"):
                visit._event_step = ("event_list", "collab", "difficulty")
            visit._confirm_event_step(page.cue)
            seen.update(page.contents())

            if page.cue == "event_list":
                if discovering:
                    for banner in page.banners:
                        if banner["status"] == "pending" and not candidate(page.banners, banner):
                            banner["status"] = "unverified"
                        catalogue.setdefault(_key(banner), banner)
                    visit.update(f"已讀取 {len(catalogue)} 個活動。")
                if decision.choice == "collab":
                    item = catalogue[_key(target)]
                    seen.clear()
                elif decision.choice == "home" and not discovering:
                    # Reaching the end without a match must not replace a
                    # missing target with a new banner in the same position.
                    for b in catalogue.values():
                        if b["status"] == "pending":
                            b["status"] = "unverified"
            elif page.cue == "difficulty":
                _levels(visit, item, first, page, events)
            elif decision.choice == "home":
                item["status"] = "unverified"

            # Persist verified observations before attempting a gesture, even
            # when the return to the lobby or a later observation fails.
            visit.activities = {**snapshot(catalogue.values()), "events": events.copy()}
            if item and item["status"] == "unverified":
                visit._scan_failure("incomplete_tiers")
            _move(visit, first, page, item, decision)
            if decision.choice in ("collab", "difficulty"):
                visit.scan_stage = decision.choice
    visit.scan_stage = "done"
    if any(b["status"] == "unverified" for b in catalogue.values()):
        visit.scan_error = _PARTIAL
