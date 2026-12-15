"""Offline replay of a real play before and after a temporarily ambiguous field rank."""

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from uuid import uuid4
import asyncio

import av

from drapo.agent_trace import records
from drapo.device import Frame, PACKAGE
from drapo.semantic import Router
from drapo.skills import SkillReader
from drapo.stream import process
from drapo.vision import Reader, FIELD_X
from portal.identity import Identity
from portal.recovery import Agent
from scripts.check_battles import recording
from scripts.check_agent_input import notice
from scripts.check_quest_stream import Recording
from scripts.farm import options


async def menu(route, images, start, clear):
    """Stall over a known role, dismiss once, and re-evaluate the chosen tier."""
    screen = notice()
    screen[:105] = images["special"].to_ndarray(format="bgr24")[:105]
    images = dict(images, overlay=av.VideoFrame.from_ndarray(screen, format="bgr24"))

    class Stream(Recording):
        def observe(self):
            self.seq += 1
            pixels = self.images[self.pages[0]].to_ndarray(format="bgr24")
            return Frame(pixels, PACKAGE, 1080, 2400, self.seq)

        def act(self, action, *, frame):
            if self.pages[0] == "overlay":
                assert 460 < action["x"] < 600 and 1370 < action["y"] < 1500, action
            return super().act(action, frame=frame)

    # Only the two synthetic labels are fed to a mock decision.
    labels = [
        dict(text="Notice", confidence=0.99, x=200, y=365, w=140, h=40),
        dict(text="Close", confidence=0.99, x=208, y=700, w=125, h=44),
    ]
    for enough in (False, True):
        source = Stream(images, ["special", "overlay", "difficulty", "depart", *clear])
        args = options(1)
        args.calibrated = route
        args.identity = Identity.sora()
        args.router = Router()
        args.report = lambda **data: source.events.append(data)
        statuses = []
        with (
            TemporaryDirectory() as folder,
            patch("drapo.stream.time", source),
            patch.object(route, "balance", return_value=(50 if enough else 20, 44)) as balance,
            patch.object(route, "open_for", return_value=True),
            patch("portal.recovery.recognize", return_value=labels),
            patch("portal.recovery.executable", return_value="mock"),
            patch("portal.recovery._ask", return_value=("notice", "close")) as ask,
        ):
            args.router.agent = Agent(
                Path(folder),
                uuid4(),
                "run",
                limit=1,
                control=True,
                report=statuses.append,
                cancelled=lambda: False,
                context={},
            )
            completed = await process(source, source, start, args, Event())
            ask.assert_called_once()
            balance.assert_called_once()
            [(_, case)] = list(records(folder))
            assert case["verified"] and case["next"] == "difficulty", (statuses, case["outcome"])
            assert completed == int(enough)
            assert source.clicks.count("overlay") == 1 and source.clicks.count("depart") == int(enough)
            assert source.clicks.count("difficulty") == int(enough)
            print("Agent notice cleared once. Rechecked tier and STP. Departures", int(enough))


async def check(route, images, start, entry):
    # The recording preserves field, hand and cue regions only. The five
    # remaining countdown ticks are simulated, as are the agent and the phone.
    frames = list(recording(Path("private/evidence/fieldB.npz")))
    before, after = frames[2][2], frames[3][2]
    reader = Reader()
    board = reader.read(before)
    assert board.field == (7, 8, 9) and board.hand == (8, 2, 4, 6)
    assert reader.played(after, board, 4)
    images = dict(
        images,
        hand=av.VideoFrame.from_ndarray(before, format="bgr24"),
        played=av.VideoFrame.from_ndarray(after, format="bgr24"),
    )
    for local in (False, True):
        stop = Event()
        responding = Event()
        swipes = []
        statuses = []

        class Stream(Recording):
            async def get(self, last, timeout):
                if self.pages[0] not in ("hand", "played"):
                    return await super().get(last, timeout)
                assert self.number == last and last < 145, (self.events[-4:], statuses)
                self.time += 0.10
                self.number += 1
                await asyncio.sleep(0.01)
                return self.number, self.images[self.pages[0]], self.time

            def act(self, action, *, frame):
                if action["op"] != "swipe":
                    return super().act(action, frame=frame)
                assert self.seq == frame.seq and self.pages.pop(0) == "hand"
                assert not swipes and action == board.swipe(4, 1080, 2400), action
                swipes.append(action)
                self.seq += 1
                return {"seq": self.seq}

        source = Stream(images, [*entry, "hand", "played"])
        original = Reader.rank

        def degrade(self, pixels, x, y, *args, **kwargs):
            rank = original(self, pixels, x, y, *args, **kwargs)
            if (
                source.pages[0] == "hand"
                and x == FIELD_X[1]
                and y == 38
                and not (local and responding.is_set())
            ):
                return rank[0], 0.75, 0.035
            return rank

        def answer(*args, **kwargs):
            responding.set()
            # When local recognition returns, this conflicting option must be dropped.
            return "turn", "play_1" if local else "play_4"

        def report(**data):
            source.events.append(data)
            if data.get("play") == "seen_on_field":
                stop.set()

        args = options(1, "off")
        args.calibrated = route
        args.identity = Identity.sora()
        args.router = Router()
        args.report = report
        with (
            TemporaryDirectory() as temp,
            patch("drapo.stream.time", source),
            patch.object(route, "balance", return_value=(50, 44)),
            patch.object(route, "open_for", return_value=True),
            patch.object(SkillReader, "ticks", return_value=5),
            patch.object(Reader, "rank", degrade),
            patch("portal.recovery.executable", return_value="mock"),
            patch("portal.recovery._ask", side_effect=answer) as ask,
        ):
            args.router.agent = Agent(
                Path(temp),
                uuid4(),
                "run",
                limit=1,
                control=True,
                report=statuses.append,
                cancelled=stop.is_set,
                context={},
            )
            await process(source, source, start, args, stop)
            ask.assert_called_once()
            [(_, case)] = list(records(temp))
            assert len(swipes) == 1 and source.events[-1]["confirmed_cards"] == 1
            assert case["verified"] is (not local) and case["acknowledged"] is (not local)
            assert case["outcome"] == ("superseded" if local else "played"), (statuses, case["outcome"])
            if not local:
                assert case["events"][-1]["image"].startswith("data:image/png;base64,")
                assert case["events"][-1]["afterAckMs"] > 0
            print("Ambiguous field", case["choice"], case["outcome"], "single verified swipe on slot 4.")
