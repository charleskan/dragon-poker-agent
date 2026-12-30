from dataclasses import dataclass, replace

import cv2 as cv
import numpy as np

from drapo.registration import clean
from .jev_menu import menu_image
from .targets import binding, digest, match_target


_FAILURES = ("missing", "sequence", "entrance", "event", "template")
RETURN_MATCHES = (*_FAILURES, "changed", "ambiguous", "matched", "matched_switch")


@dataclass(frozen=True, repr=False)
class TierPrefix:
    seq: int
    x: int
    y: int
    reason: str = "sequence"
    entrance: dict | None = None
    event: bytes | None = None
    switch: bytes | None = None


def _same_event(step, edge, memory):
    quest = memory.quest
    if not quest.event or edge.get("target") != "$event":
        return False
    if edge.get("bound") or edge.get("example"):
        return edge.get("bound") == binding("$event", quest) and edge.get("example") == digest(quest.jp)
    return (not step.replay or step.source.startswith(("loadout:", "event_run:"))
            and step.replay[0] in memory._scopes(step.source))


def _entrance(step):
    return step.tap_ack and clean(step.tap_ack[1].get("target", "")) in ("みんなと冒険開始", "みんなと冒険開始!")


def _public_switch(step, edge, shared_key):
    label = clean(edge.get("target", ""))
    if not label or label.startswith("$"):
        return False
    if step.origin == "local" and step.replay:
        return edge.get("bound") == "common" and (step.replay[0] in ("entry", "related") or step.source == shared_key)
    return step.origin == "model" and not step.replay and step.source == shared_key and not edge.get("bound")


def capture_prefix(completed, memory, shared_key):
    indices = [i for i, (step, _) in enumerate(completed) if step.selection and "$difficulty" in step.selection[0]]
    if len(indices) != 1:
        return
    index = indices[0]
    selection = completed[index][0]
    receipt = selection.selection[1]
    prefix = TierPrefix(receipt["seq"], receipt["x"], receipt["y"])
    if index < 2 or selection.action != "tap" or selection.detour or type(prefix.seq) is not int:
        return prefix
    start = index - 2
    if not completed[start][0].tap_ack:
        return prefix
    if not _entrance(completed[start][0]):
        start -= 1
        if start < 0 or not _entrance(completed[start][0]):
            return replace(prefix, reason="entrance")
    edges = []
    for i in range(start, index):
        step, after = completed[i]
        if (step.action != "tap" or step.detour or not step.tap_ack or not after
                or after != completed[i+1][0].vector or after == step.vector):
            return prefix
        seq, edge = step.tap_ack
        if type(seq) is not int or seq <= 0 or seq + index - i != prefix.seq:
            return prefix
        edges.append(edge)
    entrance, event = edges[0], edges[-1]
    if len(edges) == 3 and not _public_switch(completed[index-2][0], edges[1], shared_key):
        return replace(prefix, reason="entrance")
    if not _same_event(completed[index-1][0], event, memory):
        return replace(prefix, reason="event")
    if not all(edge.get("template") and edge.get("offset") for edge in edges):
        return replace(prefix, reason="template")
    target = {key: entrance[key] for key in ("template", "target", "offset", "variation") if key in entrance}
    return replace(prefix, reason="", entrance=target, event=event["template"],
                   switch=edges[1]["template"] if len(edges) == 3 else None)


def match_return(prefix, image):
    if not isinstance(prefix, TierPrefix):
        return "missing"
    if prefix.reason in _FAILURES:
        return prefix.reason
    if prefix.reason or not prefix.entrance or not prefix.event:
        return "template"
    if not isinstance(image, np.ndarray) or image.shape != (1200, 540, 3) or image.dtype != np.uint8:
        return "missing"
    try:
        point, reason = match_target(cv.cvtColor(menu_image(image), cv.COLOR_BGR2GRAY), prefix.entrance)
    except (AttributeError, KeyError, TypeError, ValueError, cv.error):
        return "template"
    if point:
        return "matched_switch" if prefix.switch else "matched"
    return "ambiguous" if reason == "ambiguous" else "changed"
