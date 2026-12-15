"""Replay transfer handoff, automatic inventory, the menu scan and a wrong tier."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.discovery import available
from drapo.quests import ROOT, read, select_route, preview_steps
from drapo.route import known_route
from drapo.semantic import Router
from portal.game import sample
from portal.sync import Visit


class Clock:
    def __init__(self):
        self.elapsed = 1.0

    def monotonic(self):
        return self.elapsed

    def sleep(self, n):
        self.elapsed += n


class FixtureTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc).astimezone(tz)


class Simulated:
    name = "recorded"
    path = "/recorded"

    def __init__(self, ready):
        self.ready = ready
        self.seq = 1
        self.actions = []
        self.pages = [
            sample(n)
            for n in (
                "home",
                "cardA",
                "main",
                "deck2",
                "deck3",
                "home",
                "cardsAgain",
                "spLatest",
                "home",
            )
        ]
        self.pages.extend(read(ROOT / ("event/" + key + ".png")) for key in ("list", "info", "levels"))
        self.pages.extend([sample("home"), self.pages[9], np.zeros_like(sample("home"))])

    def call(self, method, path, data):
        assert self.ready.is_set() and data == {"op": "app_info", "package": PACKAGE}
        return {"data": {"foreground": True}}

    def observe(self):
        assert self.ready.is_set(), "Captured during credential entry"
        self.seq += 1
        return Frame(self.pages[len(self.actions)].copy(), PACKAGE, 1080, 2400, self.seq)

    def act(self, action, *, frame=None):
        if action["op"] == "open_app":
            assert frame is None and not self.ready.is_set()
            return
        assert self.ready.is_set() and frame.seq == self.seq
        if len(self.actions) == 11:
            assert (
                action["x"] < 164 and action["y"] > 2120
            ), "Scan must leave via Home, never select a tier"
        self.actions.append(action)
        self.seq += 1
        return {"seq": self.seq}


def activity_only(folder):
    """An explicit refresh reads the lobby and activity list without opening inventory."""
    clock = Clock()
    ready = Event()
    ready.set()
    phone = Simulated(ready)
    phone.pages = [phone.pages[0], phone.pages[9], phone.pages[14]]
    args = SimpleNamespace(calibrated=select_route(known_route("private/pve", "local"), "grass"))
    from portal.identity import Identity

    visit = Visit(
        Identity.sora(), lambda *a, **kw: None, router=Router(), folder=folder, events_only=True
    )
    visit.pause = clock.sleep

    def logged_in():
        first = visit.frame()
        visit.note(first, "home")
        visit.home_seq = first.seq
        clock.sleep(0.3)

    visit.login = logged_in
    with patch("portal.sync.time", clock), patch("portal.scout.time", clock), patch(
        "portal.scout.datetime", FixtureTime
    ):
        assert asyncio.run(visit(phone, args, Event())) == 1
    assert len(visit.images) == 1 and len(phone.actions) == 2 and len(visit.activities["rows"]) == 3
    assert all(a["op"] == "tap" and 200 < a["x"] < 700 and a["y"] < 2000 for a in phone.actions)
    print("Activity-only refresh skipped all deck and SP menus", flush=True)


def check():
    clock = Clock()
    ready = Event()
    phone = Simulated(ready)
    phases = []
    decisions = []

    def update(text, **kw):
        phases.append(kw.get("phase"))
        if kw.get("phase") == "handoff":
            assert phone.seq == 1 and not phone.actions
            ready.set()

    router = Router(notify=lambda cue, d, facts: decisions.append((cue, d.origin, d.handler)))
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        base = known_route("private/pve", "local")
        args = SimpleNamespace(calibrated=select_route(base, "grass"))
        v = Visit(None, update, router=router, enrol=ready, character="Sora", folder=folder)
        v.pause = clock.sleep
        with patch("portal.sync.time", clock), patch("portal.scout.time", clock), patch(
            "portal.scout.datetime", FixtureTime
        ):
            assert asyncio.run(v(phone, args, Event())) == 1
        assert v.identity and v.activities, (phases, decisions)
        assert len(phone.actions) == 14, (len(phone.actions), decisions)
        assert v.activities["rows"][0]["status"] == "special"
        assert v.activities["rows"][1]["locked"] == [3, 5, 10, 12]
        assert len(v.activities["keys"]) == 2
        assert all(not list(p.glob("depart.png")) for p in folder.iterdir())
        profile = v.read()
        assert len(profile["deck"]["slots"]) == 13 and profile["sp"]["slots"][2]["id"] == "absolute"
        assert (profile["stp"], profile["capacity"], profile["stones"]) == (66, 44, 0)
        print("Home, deck, SP, three activities, two open tiers. No tier tapped.", flush=True)
        assert decisions and all(origin == "local" for _, origin, _ in decisions)
        assert not router.counts.get("codex")
        print("Handler changes", router.counts)
        for quest in available(folder, v.activities):
            route = select_route(base, quest.key, preview=True, entry=quest)
            assert [k for k, _ in preview_steps(route)] == [
                "start",
                "special",
                "event_list",
                "collab",
                "difficulty",
            ]
            v.identity.replace_names(route)
            for tier, name in (("初級", "beginner"), ("上級", "higher")):
                frame = Frame(read(ROOT / ("event/" + name + ".png")), PACKAGE, 1080, 2400, 5)
                with patch("drapo.discovery.monotonic", clock.monotonic):
                    decision = route.match(frame)
                assert bool(decision) == (quest.difficulty == tier), (tier, decision)
                clock.sleep(1.0)
            print("Checked exact confirmation for", quest.difficulty, quest.stp, "STP")
            if quest.difficulty == "初級":
                from scripts.check_quest_stream import replay

                asyncio.run(replay(scanned=route))
        activity_only(folder)


if __name__ == "__main__":
    from portal.launch import django

    django.setup()
    check()
