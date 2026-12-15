"""Typed game inputs. Never turn model text or raw coordinates into commands."""

from dataclasses import dataclass
from time import monotonic, sleep

import cv2 as cv
import numpy as np

from .device import PACKAGE

ALLOWED = {
    "notice": {"close", "later", "back"},
    "guide": {"close", "next", "back"},
    "connection_error": {"retry", "close", "back"},
    "turn": {"play_1", "play_2", "play_3", "play_4"},
}


def button_action(box):
    x, y, w, h = box
    if any(type(v) is not int for v in box) or not (
        30 <= x < x + w <= 510 and 330 <= y < y + h <= 970 and 20 <= w <= 236 and 12 <= h <= 59
    ):
        raise ValueError("Unverified button geometry")
    return {"op": "tap", "x": 2 * x + w, "y": 2 * y + h}


@dataclass(frozen=True)
class Proposal:
    trace: object
    choice: str
    view: object
    scene: str


@dataclass
class Menu:
    png: bytes
    targets: dict
    screen: object
    features: tuple

    def matches(self, other, choice):
        if not other or self.features != other.features or choice not in other.targets:
            return False
        return (
            set(self.targets) == set(other.targets)
            and max(abs(a - b) for a, b in zip(self.targets[choice], other.targets[choice])) <= 4
            and self.still(other.screen, choice)
        )

    def still(self, screen, choice):
        if screen.shape != self.screen.shape:
            return False
        x, y, w, h = self.targets[choice]
        diff = cv.absdiff(self.screen, screen)
        # Both the full panel and the chosen button must still match.
        region = diff[y - 6 : y + h + 6, x - 8 : x + w + 8]
        panel = diff[190:970, 30:510]
        return region.mean() < 9 and panel.mean() < 7 and (panel > 36).mean() < 0.055

    def command(self, choice):
        return button_action(self.targets[choice])


def dispatched(phone, frame, action, trace, veto):
    """Persist intent first. The only retry after a lost acknowledgment is a read."""
    trace.add("dispatch", action=action, sequence=frame.seq, size=[frame.width, frame.height])
    reason = veto()
    if reason:
        trace.close(reason)
        return None
    try:
        reply = phone.act(action, frame=frame)
        seq = reply.get("seq") if isinstance(reply, dict) else None
        if type(seq) is not int or seq <= frame.seq:
            raise RuntimeError("Unconfirmed device input")
    except Exception:
        trace.close("ack_unknown")
        raise
    trace.add("ack", sequence=seq)
    return seq


def tap(proposal, *, phone, sequence, identity, inspect, cancelled, foreground, known, pause=sleep):
    """Use the same sequence-checked observation protocol for sync, scans and video.

    The caller adopts the latest observation sequence even if the gesture is vetoed.
    """
    from .agent_trace import picture

    trace, choice, original = proposal.trace, proposal.choice, proposal.view
    seq = sequence

    def end(reason, plan="stop"):
        trace.close(reason)
        return plan, seq

    def fresh():
        nonlocal seq
        if cancelled():
            return None
        start = monotonic()
        f = phone.observe()
        if (
            f.package != PACKAGE
            or (f.width, f.height) != (1080, 2400)
            or type(f.seq) is not int
            or f.seq != seq + 1
            or abs(f.image.shape[0] / f.image.shape[1] - 1200 / 540) > 0.01
        ):
            raise RuntimeError("Recovery observation changed device or sequence")
        seq = f.seq
        f.captured = start
        f.image = cv.resize(f.image, (540, 1200), interpolation=cv.INTER_AREA)
        if cancelled() or not identity.owns(f.image):
            return None
        return f

    try:
        if identity is None or cancelled():
            return end("cancelled")
        foreground(phone)
        first = fresh()
        if first is None:
            return end("cancelled" if cancelled() else "identity_lost")
        if known(first):
            return end("superseded", "rescan")
        current = inspect(first.image)
        if not original.matches(current, choice):
            return end("target_changed", "rescan")
        pause(0.12)
        foreground(phone)
        last = fresh()
        if last is None:
            return end("cancelled" if cancelled() else "identity_lost")
        if (
            known(last)
            or not current.still(last.image, choice)
            or not original.still(last.image, choice)
        ):
            return end("target_changed", "rescan")
        # Re-read the label and sensitive text immediately before dispatch.
        latest = inspect(last.image)
        if not current.matches(latest, choice) or not original.matches(latest, choice):
            return end("target_changed", "rescan")
        action = latest.command(choice)
        trace.add(
            "validated",
            sequence=seq,
            box=latest.targets[choice],
            image=picture(latest.png),
            captureMs=round((monotonic() - last.captured) * 1000),
        )

        def expired():
            # Static menus use the same 10s paired-observation budget as sync.
            # Clousd /observe alone can take over three seconds.
            if cancelled():
                return "cancelled"
            if monotonic() - last.captured > 5 or monotonic() - first.captured > 10:
                return "expired"

        if reason := expired():
            return end(reason)
        seq_after = dispatched(phone, last, action, trace, expired)
        if seq_after is None:
            return "stop", seq
        seq = seq_after
        pause(0.65)
        for _ in range(3):
            after = fresh()
            if after is None:
                return end("unverified")
            if known(after):
                trace.add("changed", sequence=seq, known=True)
                return "changed", seq
            if not latest.still(after.image, choice):
                post = inspect(after.image)
                if not post or choice not in post.targets:
                    extra = {"image": picture(post.png)} if post else {}
                    trace.add("changed", sequence=seq, known=False, **extra)
                    return "changed", seq
            pause(0.45)
        return end("unchanged")
    except Exception:
        if not trace.closed:
            trace.close("unverified")
        raise


@dataclass(frozen=True)
class TurnView:
    board: object
    features: tuple
    png: bytes
    ranks: object
    ticks: int

    @property
    def targets(self):
        return {"play_" + str(i): i for i in self.board.enabled}

    def matches(self, other):
        return bool(
            other
            and self.features == other.features
            and abs(self.board.y - other.board.y) <= 5
            and other.ticks <= self.ticks + 1
            and cv.absdiff(self.ranks, other.ranks).mean() < 9
        )


def turn_view(image, detail, skills):
    """Only send glyph strips for a positively identified but ambiguous four-card turn."""
    from .vision import Board

    if (
        not skills
        or detail.get("dialogue")
        or detail.get("marker", 0) < 0.79
        or detail.get("enabled") != (1, 2, 3, 4)
        or len(detail.get("hand", ())) != 4
        or len(detail.get("field", ())) != 7
        or skills.menu_visible(image)
    ):
        return None
    y = detail["y"]
    hand = detail["hand"]
    field = detail["field"]
    if min(r[1] for r in hand) < 0.64:
        return None

    def rank(h):
        return int(h[0]) if h[1] >= 0.77 and h[2] >= 0.041 else 0

    hand_ids = tuple(map(rank, hand))
    field_ids = tuple(map(rank, field))
    board = Board(tuple(v for v in field_ids if v), hand_ids, y, 0)
    ticks = skills.ticks(image, board)
    if ticks is None or ticks < 2:
        return None
    sample = rank_strips(image, y)
    if not sample:
        return None
    ranks, png = sample
    return TurnView(board, (hand_ids, field_ids), png, ranks, ticks)


def rank_strips(image, y):
    """Use only the two rank rows for the request and the played-card evidence."""
    from .vision import normalize, HAND_X, FIELD_X

    screen = normalize(image)
    if not 210 <= y <= len(screen) - 219:
        return None
    # Rebuild the two rows from the ranks alone. No character art, chat, HUD or names.
    ranks = np.zeros((148, 512), np.uint8)
    for i, x in enumerate(FIELD_X):
        ranks[7:59, 7 + 72 * i : 65 + 72 * i] = cv.cvtColor(
            screen[y - 195 : y - 143, x - 29 : x + 29], cv.COLOR_BGR2GRAY
        )
    for i, x in enumerate(HAND_X):
        ranks[79:141, 31 + 128 * i : 97 + 128 * i] = cv.cvtColor(
            screen[y + 154 : y + 216, x - 33 : x + 33], cv.COLOR_BGR2GRAY
        )
    ok, encoded = cv.imencode(".png", ranks)
    return (ranks, encoded.tobytes()) if ok else None
