"""The navigation agent records what it sees while exploring Special."""
from datetime import datetime, timezone
import json
from time import monotonic

from drapo.discovery import snapshot
from drapo.registration import Unrecognized
from .cloud_vision import event_key
from .menu_session import device_action


_GOAL = (
    "Explore the Special event catalogue. Navigate freely, scroll for more and inspect each event's "
    "difficulty list. Never select a level or depart. Use record_event for each event visible, then "
    "append visible levels to that same title and end time as you explore. Read exact game titles, "
    "difficulty names, STP cost and whether this account can enter. Use null for unreadable data. "
    "Record only game catalogue data, never player text. Dates are Japan time. "
    "Compare the current view with saved observations. Record new events or missing level details first. "
    "If scrolling reveals nothing new, change approach or move on. Do not report duplicates. "
    "When exploration is complete return home and finish."
)


def record(catalogue, report):
    title = report["title"].strip()
    until = report["until"]
    if until:
        end = datetime.fromisoformat(until)
        if end.tzinfo is None:
            raise ValueError
        if end <= datetime.now(timezone.utc):
            return
        until = end.astimezone(timezone.utc).isoformat()
    matches = [key for key in catalogue if key[0] == title]
    if not until and len(matches) == 1:
        until = matches[0][1]
    if until and (title, None) in catalogue:
        catalogue[title, until] = catalogue.pop((title, None))
    levels = catalogue.setdefault((title, until), {})
    for entry in report["levels"]:
        name = entry["name"].strip()
        levels[name] = dict(name=name, stp=entry["stp"], access=entry["access"])


def activity_snapshot(catalogue, version):
    rows, events, public = [], {}, {}
    for (title, until), levels in catalogue.items():
        keys = []
        for i, tier in enumerate(levels.values()):
            if not until or not tier["stp"]:
                continue
            data = dict(jp=title, level=tier["name"], row=i, cost=tier["stp"], until=until)
            key = event_key(data)
            public[key] = data
            if tier["access"] == "open":
                events[key] = data
                keys.append(key)
        rows.append(dict(title=title, until=until, levels=keys, locked=[], status="ready" if keys else "unverified"))
    return dict(snapshot(rows), events=events, build=version, public=dict(keys=list(public), events=public),
                observations=[dict(title=t, until=u, levels=list(levels.values()))
                              for (t, u), levels in catalogue.items()])


def scan(visit):
    visit.scan_error, visit.scan_stage, visit.scan_home = "", "event_list", False
    visit.update("正在探索活動和難度", phase="events")
    session = visit.menu_session
    session.reset()
    catalogue = {}
    deadline = visit.navigation_deadline
    log = getattr(visit.runner, "screen_log", None)
    goal = _GOAL + " Current time: " + datetime.now(timezone.utc).isoformat()
    feedback = ""
    while monotonic() < deadline:
        frame = visit.capture()
        saved = visit.activities["observations"] if visit.activities else []
        state = json.dumps(saved, ensure_ascii=False, separators=(",", ":"))
        step = session.read(frame.image, goal=f"{goal} {feedback} Saved observations: {state}", options={},
                            seq=frame.seq, at=frame.captured, phase="events", memory=visit.memory, reader=None,
                            last_action=session.last_input.get("op") if session.last_input else None,
                            screen_log=log, deadline=deadline, rows=[])
        if step.choice == "wait":
            visit.pause(1)
            continue
        decision = session.review()
        visit.check()
        if decision.choice == "record_event":
            try:
                record(catalogue, decision.event)
            except ValueError:
                feedback = "Invalid end time. Provide ISO 8601 with timezone or null."
                continue
            feedback = ""
            if not catalogue:
                feedback = "That event has already ended. Continue with current events."
                continue
            visit.activities = activity_snapshot(catalogue, visit.memory.version)
            if saved == visit.activities["observations"]:
                feedback = "No new catalogue information. Move on to unread levels or another event."
                continue
            feedback = "Catalogue updated. Check what remains unread."
            visit.update(f"已記錄 {len(catalogue)} 個活動、{sum(map(len, catalogue.values()))} 個難度。")
        elif decision.choice == "finish":
            session.progress()
            visit.scan_home = True
            visit.scan_stage = "done"
            if not catalogue:
                visit.scan_error = "未讀到活動資料。"
            elif any(not end or not tiers or any(t["access"] == "unknown" or
                     t["access"] == "open" and not t["stp"] for t in tiers.values())
                     for (_, end), tiers in catalogue.items()):
                visit.scan_error = "部分活動的難度仍待核對。"
            return
        elif decision.choice == "wait":
            visit.pause(1)
        else:
            fresh = visit.capture()
            visit._check_menu(fresh)
            action = session.ground(decision, fresh.image, seq=fresh.seq, at=fresh.captured, rows=[])
            if action:
                visit._act(fresh, device_action(action), visit.menu_max_age)
                session.acknowledge(decision)
                feedback = ""
                visit.pause(1)
    raise Unrecognized("活動掃描已達工作時限。")
