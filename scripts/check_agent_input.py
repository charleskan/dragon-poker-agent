"""Drive a synthetic notice and in-memory phone. --codex sends only two test labels."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

import cv2 as cv
import numpy as np

from drapo.agent_trace import records
from drapo.device import Frame, PACKAGE
from drapo.semantic import Router
from drapo.agent_input import Proposal
from portal import recovery


def notice():
    screen = np.zeros((1200, 540, 3), np.uint8)
    cv.putText(
        screen, "Notice", (201, 401), cv.FONT_HERSHEY_SIMPLEX, 1.4, (255, 255, 255), 3, cv.LINE_AA
    )
    cv.rectangle(screen, (169, 682), (371, 766), (190, 99, 15), -1)
    cv.putText(
        screen, "Close", (211, 738), cv.FONT_HERSHEY_SIMPLEX, 1.35, (255, 255, 255), 3, cv.LINE_AA
    )
    return screen


def example_turn(folder, job):
    """Synthetic browser fixture, with independent before and after rank strips."""
    from drapo.agent_trace import Trace, picture
    from drapo.vision import Board

    def sample(played=False):
        im = np.zeros((148, 512), np.uint8)
        for i, rank in enumerate("6 7 8 9" if played else " 7 8 9 "):
            cv.putText(im, rank, (19 + i * 72, 48), cv.FONT_HERSHEY_SIMPLEX, 1.3, 255, 2, cv.LINE_AA)
        for i, rank in enumerate("824" if played else "8246"):
            cv.putText(im, rank, (48 + i * 128, 126), cv.FONT_HERSHEY_SIMPLEX, 1.3, 255, 2, cv.LINE_AA)
        return cv.imencode(".png", im)[1].tobytes()

    board = Board((8, 9), (8, 2, 4, 6), 989, 0)
    first = sample()
    log = Trace(
        folder,
        job=job,
        operation="run",
        reason="unreadable_turn",
        mode="control",
        route="hand",
        window={"frames": 4, "span": 310},
        targets={"play_" + str(i): i for i in board.enabled},
        png=first,
        context=dict(
            hand=board.hand,
            field=[0, 0, 0, 8, 0, 9, 0],
            ticks=5,
            anchor=board.y,
            model=recovery.MODEL,
            tier=recovery.TIER,
            effort=recovery.EFFORT,
            pattern="sample-turn",
        ),
    )
    log.add("decision", scene="turn", choice="play_4")
    log.add(
        "validated", image=picture(first), sequence=5, slot=4, anchor=board.y, ticks=4, turnAgeMs=1000
    )
    log.add("dispatch", action=board.swipe(4, 1080, 2400), sequence=5, size=[1080, 2400])
    log.add("ack", sequence=6)
    log.close("played", image=picture(sample(True)), afterAckMs=380)


class Phone:
    def __init__(self, screen):
        self.screen = screen
        self.seq = 1
        self.inputs = []

    def check_game(self):
        pass

    def owns(self, image):
        return True

    def observe(self):
        self.seq += 1
        return Frame(self.screen.copy(), PACKAGE, 1080, 2400, self.seq)

    def act(self, action, *, frame):
        assert frame.seq == self.seq
        assert action["op"] == "tap" and 350 < action["x"] < 736 and 1364 < action["y"] < 1532
        self.inputs.append(action)
        self.screen[:] = 0
        self.seq += 1
        return {"seq": self.seq}


def test(folder, live):
    start = monotonic()
    phone = Phone(notice())
    view = recovery.menu_view(phone.screen)
    assert view and set(view.targets) == {"close"}, recovery.recognize(phone.screen)
    events = []
    owner = Router()
    owner.agent = recovery.Agent(
        folder,
        uuid4(),
        "sync",
        control=True,
        limit=1,
        report=events.append,
        cancelled=lambda: False,
        context={},
    )
    owner.decide("home")
    for _ in range(3):
        result = owner.recover(phone.screen.copy(), verify=lambda: True)
    assert isinstance(result, Proposal), events
    assert result.choice == "close"
    state, next_seq = owner.agent.apply_menu(
        result,
        phone=phone,
        sequence=1,
        identity=phone,
        cancelled=lambda: False,
        known=lambda f: not f.image.any(),
    )
    assert state == "rescan" and next_seq == phone.seq == 5 and len(phone.inputs) == 1
    owner.agent.resumed("home")
    record = next(records(folder))[1]
    assert record["verified"] and record["acknowledged"]
    assert [x["event"] for x in record["events"]] == [
        "requested",
        "decision",
        "validated",
        "dispatch",
        "ack",
        "changed",
        "result",
    ]
    print(
        "codex-proxy" if live else "mock",
        events,
        record["action"],
        record["outcome"],
        "inference ms",
        record["latencyMs"],
        "total",
        round(monotonic() - start, 2),
        "s",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", action="store_true")
    enabled = parser.parse_args().codex
    with TemporaryDirectory() as tmp:
        if enabled:
            test(Path(tmp), True)
        else:
            with (
                patch.object(recovery, "_ask", return_value=("notice", "close")),
                patch.object(recovery, "executable", return_value="mock"),
            ):
                test(Path(tmp), False)
