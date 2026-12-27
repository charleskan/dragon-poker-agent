from hashlib import sha256

import cv2 as cv
from django.db.models import Q
from django.utils import timezone

from .models import VisualTransition
from .targets import binding, common_taps, digest, match_target


def entry_examples(rows, tenant, quest, vector_size, *, same_event=False):
    paths, frontier = {}, set()
    rows = rows.filter(tenant=tenant, scope__startswith="g:", action="tap", knowledge__example__gt="")
    if same_event:
        rows = rows.filter(knowledge__example=digest(quest.jp), expires_at=quest.until,
                           knowledge__target__in=("$event", "$difficulty"))
    else:
        rows = rows.exclude(knowledge__example=digest(quest.jp)).filter(
            Q(knowledge__target="$event") | Q(knowledge__bound="common"))
    for row in rows.select_related("knowledge"):
        edge = row.knowledge
        scope = row.scope, edge.example
        vector = bytes(row.vector)
        if len(vector) != vector_size + 4:
            continue
        source = (*scope, "#" + sha256(vector[:-4]).hexdigest()[:23])
        if same_event:
            end = edge.target == "$difficulty" and edge.bound and edge.bound != binding("$difficulty", quest)
            step = edge.target == "$event" and edge.bound == binding("$event", quest)
        else:
            end = edge.target == "$event" and edge.bound
            step = edge.bound == "common" and edge.target and not edge.target.startswith("$")
        if end:
            frontier.add(source)
        elif step and edge.template and row.successor.startswith("#"):
            paths.setdefault((*scope, row.successor), []).append((source, row))
    examples = {}
    while frontier:
        for source, row in paths.pop(frontier.pop(), ()):
            if not same_event:
                frontier.add(source)
            edge = row.knowledge
            info = dict(template=bytes(edge.template), variation=bytes(edge.variation or b""),
                        target=edge.target, offset=edge.offset, bound=edge.bound, example=edge.example)
            examples[("sibling" if same_event else "entry", row.pk)] = (bytes(row.vector)[:-4], info, row)
    return examples


def entry_tap(examples, vector, screen):
    from .visual_memory import similar

    now = timezone.now()
    gray = None
    matches = {}
    for key, (source, edge, row) in examples.items():
        if row.verified <= now - VisualTransition.FRESH_FOR or row.expires_at and row.expires_at <= now:
            continue
        if not similar(source, vector, whole=True):
            continue
        if gray is None:
            gray = cv.cvtColor(screen, cv.COLOR_BGR2GRAY)
        point, reason = match_target(gray, edge)
        if reason == "ambiguous":
            return None
        if point:
            matches[key] = edge, point
    if not matches:
        return None
    if all(k[0] == "entry" for k in matches) and len({edge["example"] for edge, _ in matches.values()}) < 2:
        return None
    points = common_taps(matches.values())
    if points:
        best = max((k for k, (_, p) in matches.items() if p in points), key=lambda k: (examples[k][2].verified, k))
        return "tap", examples[best][2].successor, None, matches[best][1], best
