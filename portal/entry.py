from hashlib import sha256

import cv2 as cv
from django.db.models import Q
from django.utils import timezone

from .models import VisualTransition
from .targets import common_taps, digest, match_target


def entry_examples(rows, tenant, quest, vector_size):
    paths, frontier = {}, set()
    rows = rows.filter(tenant=tenant, scope__startswith="g:", action="tap", knowledge__example__gt="").exclude(
        knowledge__example=digest(quest.jp)).filter(Q(knowledge__target="$event") | Q(knowledge__bound="common"))
    for row in rows.select_related("knowledge"):
        edge = row.knowledge
        scope = row.scope, edge.example
        vector = bytes(row.vector)
        if len(vector) != vector_size + 4:
            continue
        source = (*scope, "#" + sha256(vector[:-4]).hexdigest()[:23])
        if edge.target == "$event" and edge.bound:
            frontier.add(source)
        elif (edge.bound == "common" and edge.target and not edge.target.startswith("$")
              and edge.template and row.successor.startswith("#")):
            paths.setdefault((*scope, row.successor), []).append((source, row))
    examples = {}
    while frontier:
        for source, row in paths.pop(frontier.pop(), ()):
            frontier.add(source)
            edge = row.knowledge
            info = dict(template=bytes(edge.template), variation=bytes(edge.variation or b""),
                        target=edge.target, offset=edge.offset, bound=edge.bound, example=edge.example)
            examples[("entry", row.pk)] = (bytes(row.vector)[:-4], info, row)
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
    if len({edge["example"] for edge, _ in matches.values()}) < 2:
        return None
    points = common_taps(matches.values())
    if points:
        best = max((k for k, (_, p) in matches.items() if p in points), key=lambda k: (examples[k][2].verified, k))
        return "tap", examples[best][2].successor, None, matches[best][1], best
