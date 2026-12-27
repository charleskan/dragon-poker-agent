from collections import Counter

import cv2 as cv
import numpy as np
from django.utils import timezone

from .cloud_vision import event_quests
from .entry import entry_tap
from .jev_menu import menu_image
from .menus import normalize
from .models import VisualTransition
from .targets import bounds, common_taps, match_target
from .visual_memory import Memory, menu_vector, similar
from .vmos_route import V08Route


def _waits(job, memory, vector):
    data = job.tenant.activities
    if not memory.quest.event or not memory.version or not data or data.get("build") != memory.version:
        return {}
    goal = V08Route.loadout_key(job.detail)
    scopes = {memory._scopes(goal, quest=q)[1] for q in event_quests(data, vmos=True)}
    scopes.discard(memory._scopes(goal)[1])
    prior = VisualTransition.active(job.tenant, version=memory.version).filter(
        verified__lt=job.created, scope__in=scopes, action="wait", successor="battle",
        knowledge__relation="wait", knowledge__object="battle", knowledge__duration_ms__gt=0,
    ).values_list("scope", "vector", "knowledge__duration_ms")
    available, matched = set(), {}
    for scope, source, ms in prior:
        if not source or len(source) != len(vector) or not any(bytes(source)):
            continue
        available.add(scope)
        if bytes(source) == vector or similar(bytes(source), vector):
            matched[scope] = min(ms, matched.get(scope, ms))
    return dict(wait_stages=len(available), wait_matches=len(matched), wait_ms=min(matched.values(), default=None))


def _transfer(job, memory, gray, vector):
    rows = VisualTransition.active(job.tenant, version=memory.version).filter(
        scope__startswith="g:", action="tap", knowledge__bound="common", knowledge__example__gt="",
    ).exclude(scope__in=memory._scopes(V08Route.shared_key))
    totals = Counter()
    events, matches, pages = set(), set(), []
    linked = []
    for row in rows.select_related("knowledge"):
        if row.verified >= job.created:
            totals["updated_since_start"] += 1
            continue
        edge = row.knowledge
        if not edge.template:
            continue
        events.add(edge.example)
        totals["templates"] += 1
        info = dict(template=bytes(edge.template), variation=bytes(edge.variation or b""),
                    target=edge.target, offset=edge.offset, bound=edge.bound)
        point, reason = match_target(gray, info)
        if reason == "ambiguous" and ("entry", row.pk) in memory.entries:
            totals["ambiguous_prefix"] += 1
        if not point:
            continue
        matches.add(edge.example)
        aligned_page = similar(vector, bytes(row.vector)[:len(vector)], whole=True)
        if ("entry", row.pk) in memory.entries:
            linked.append((info, point, edge.example, aligned_page))
        if aligned_page:
            pages.append((info, point, edge))
    aligned = common_taps([(info, point) for info, point, _ in pages]) if pages else set()
    return dict(totals, events=len(events), matched_events=len(matches),
                linked_matches=len({e for _, _, e, _ in linked}),
                linked_anchors=len({e for _, _, e, a in linked if a}),
                linked_agree=bool(linked and common_taps([(i, p) for i, p, _, _ in linked])),
                page_events=len({e.example for _, _, e in pages}),
                labels=len({e.target for _, _, e in pages}),
                descriptions=len({(e.subject, e.relation, e.target, e.object) for _, _, e in pages}),
                agrees=bool(aligned))


def replay_frame(job, quest, raw):
    image = menu_image(normalize(cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_COLOR)))
    vector = menu_vector(image)
    gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    goals = V08Route.goals(job.detail)
    memory = Memory(job.tenant, {}, quest, goals=goals)
    result = {}
    scopes = ((V08Route.loadout_key(job.detail), "private"), (V08Route.shared_key, "shared"))
    for goal, name in scopes:
        step = memory.recommend(goal, vector, screen=image)
        now = timezone.now()
        context = set(memory._context(goal, vector, page=True)[2])
        route = memory._route(goal, context, now)
        candidates = Counter()
        for key, edge in memory.edges.items():
            if not edge.get("template") or not memory._active_edge(goal, key, now):
                continue
            point, reason = match_target(gray, edge)
            if not point and key not in route:
                continue
            label = edge.get("target")
            if label not in ("$event", "$difficulty", "$deck", "$sp"):
                label = "named" if label else "unnamed"
            box = tuple(map(round, bounds(edge, point))) if point else None
            candidates[(label, point, box, reason, key in context, key in route)] += 1
        result[name] = dict(action=step[0] if step else None, point=step[3] if step else None,
                            miss=memory.last_miss, source_count=len(context), route_count=len(route),
                            candidates=[dict(target=t, point=p, box=b, reason=r, source=s, route=g, count=n)
                                        for (t, p, b, r, s, g), n in candidates.most_common(32)])
    memory.refresh(verified_before=job.created)
    for goal, name in scopes:
        step = memory.recommend(goal, vector, screen=image)
        result[name]["prior_action"] = step[0] if step else None
        result[name]["prior_miss"] = memory.last_miss
        result[name]["without_new_examples"] = step[3] if step else memory.last_miss
    transfer = _transfer(job, memory, gray, vector)
    transfer["prefix_events"] = len({edge["example"] for k, (_, edge, _) in memory.entries.items() if k[0] == "entry"})
    transfer["prior_transfer"] = bool(step and step[-1][0] == "entry")
    transfer["prior_same_event"] = bool(step and step[-1][0] in ("related", "sibling"))
    if quest.event:
        transfer.update(_waits(job, memory, vector))
        proposal = memory.recommend(V08Route.shared_key, vector, screen=image, corroborate=True) if not step else None
        transfer["corroborated_point"] = proposal[3] if proposal and proposal[-1][0] in ("entry", "related") else None
        siblings = {k: v for k, v in memory.entries.items() if k[0] == "sibling"}
        transfer["sibling_links"] = len(siblings)
        transfer["sibling_match"] = bool(entry_tap(siblings, vector, image))
    result["shared"]["transfer"] = transfer
    return result


def compare_home(signature, raw):
    from .vmos_panels import name_strip, seen
    from .vmos_route import V08Identity
    from .vmos_visit import _blocked

    image = cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_COLOR)
    if image is None or not signature or not seen(image, "home") or _blocked(image):
        return {"evidence": "insufficient"}
    try:
        tag = V08Identity(signature)
    except ValueError:
        return {"evidence": "insufficient"}
    crop = cv.cvtColor(name_strip(image), cv.COLOR_BGR2GRAY)
    score, error, dx, dy = tag.comparison(crop)
    return dict(evidence="single_jpeg_current_reference", correlation=round(score, 4),
                mean_error=round(error, 2), dx=dx, dy=dy,
                correlation_ok=score >= .916, error_ok=error < 17)
