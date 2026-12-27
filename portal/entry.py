from hashlib import sha256

import cv2 as cv
from django.db.models import Q
from django.utils import timezone

from .models import VisualTransition
from .targets import binding, common_taps, digest, match_target


def entry_examples(rows, tenant, quest, vector_size, *, scroll_scopes=None):
    paths, frontier, tiers, siblings = {}, set(), set(), []
    event = digest(quest.jp)
    if scroll_scopes:
        moves = rows.filter(tenant=tenant, scope__in=scroll_scopes, action="swipe", consecutive_failures=0,
                            successor__startswith="#").values_list("scope", "vector", "successor")
        for name, data, successor in moves:
            if len(data) != vector_size + 8:
                continue
            source = "#" + sha256(bytes(data)[:-8]).hexdigest()[:23]
            scope = name, scroll_scopes[name]
            paths.setdefault((*scope, successor), []).append(((*scope, source), None))
    rows = rows.filter(tenant=tenant, scope__startswith="g:", action="tap", knowledge__example__gt="").filter(
        Q(knowledge__target__in=("$event", "$difficulty")) | Q(knowledge__bound="common"))
    for row in rows.select_related("knowledge"):
        edge = row.knowledge
        if scroll_scopes is not None and scroll_scopes.get(row.scope) != edge.example:
            continue
        scope = row.scope, edge.example
        vector = bytes(row.vector)
        if len(vector) != vector_size + 4:
            continue
        source = (*scope, "#" + sha256(vector[:-4]).hexdigest()[:23])
        same = edge.example == event
        if same and (not quest.event or row.expires_at != quest.until):
            continue
        if edge.target == "$difficulty" and same and edge.bound and edge.bound != binding("$difficulty", quest):
            tiers.add(source)
        if edge.target == "$event" and not same and edge.bound:
            frontier.add(source)
        if not edge.template or not row.successor.startswith("#"):
            continue
        dest = (*scope, row.successor)
        if same and edge.target == "$event" and edge.bound == binding("$event", quest):
            siblings.append((source, dest, row))
        elif edge.bound == "common" and edge.target and not edge.target.startswith("$"):
            paths.setdefault(dest, []).append((source, row))
    accepted = []
    for source, dest, row in siblings:
        if dest in tiers:
            frontier.add(source)
            accepted.append(row)
    while frontier:
        for source, row in paths.pop(frontier.pop(), ()):
            frontier.add(source)
            if row is not None:
                accepted.append(row)
    examples = {}
    for row in accepted:
        edge = row.knowledge
        info = dict(template=bytes(edge.template), variation=bytes(edge.variation or b""),
                    target=edge.target, offset=edge.offset, bound=edge.bound, example=edge.example,
                    same=edge.example == event)
        examples[("sibling" if edge.target == "$event" else "entry", row.pk)] = (bytes(row.vector)[:-4], info, row)
    return examples


def entry_tap(examples, vector, screen, *, preferred=None):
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
    points = common_taps(matches.values())
    if not points:
        return None
    kind = "sibling"
    if all(k[0] == "entry" for k in matches):
        if len({e["example"] for e, _ in matches.values()}) < 2:
            return None
        other = {e["example"] for e, _ in matches.values() if not e["same"]}
        kind = "entry" if len(other) >= 2 else "related"
    best = max((k for k, (_, p) in matches.items() if p in points),
               key=lambda k: ((kind, k[1]) == preferred, examples[k][2].verified, k))
    return "tap", examples[best][2].successor, None, matches[best][1], (kind, best[1])
