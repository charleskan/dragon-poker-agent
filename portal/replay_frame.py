from collections import Counter

import cv2 as cv
import numpy as np
from django.utils import timezone

from drapo.quests import CATALOGUE
from .entry import entry_examples, entry_tap
from .jev_menu import menu_image
from .menus import normalize
from .models import VisualTransition
from .screen_log import MAX_IMAGE_BYTES
from .targets import bounds, common_taps, digest, match_target
from .visual_memory import Memory, menu_vector, similar
from .vmos_observer import same_menu
from .vmos_route import V08Route


def _ordinary(memory):
    return {memory._scopes(V08Route.shared_key, quest=q)[0]: digest(q.jp)
            for q in CATALOGUE.values() if not q.event}


def _transfer(job, memory, gray, vector):
    rows = VisualTransition.active(job.tenant, version=memory.version).filter(
        scope__startswith="g:", action="tap", knowledge__bound="common", knowledge__example__gt="",
    ).exclude(scope__in=memory._scopes(V08Route.shared_key))
    totals = Counter()
    events, matches, pages = set(), set(), []
    linked = []
    ordinary = _ordinary(memory)
    for row in rows.select_related("knowledge"):
        edge = row.knowledge
        if memory.quest.event:
            if row.scope in ordinary or edge.example in ordinary.values():
                continue
        elif ordinary.get(row.scope) != edge.example:
            continue
        if row.verified >= job.created:
            totals["updated_since_start"] += 1
            continue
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


def _prior_views(previous, image, vector, edge, point):
    for pk, raw in previous:
        if not raw or len(raw) > MAX_IMAGE_BYTES or bytes(raw[:3]) != b"\xff\xd8\xff" or bytes(raw[-2:]) != b"\xff\xd9":
            continue
        frame = cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_COLOR)
        if frame is None:
            continue
        prior = menu_image(normalize(frame))
        match, reason = match_target(cv.cvtColor(prior, cv.COLOR_BGR2GRAY), edge)
        yield dict(incident_id=pk, exact=np.array_equal(prior, image), unchanged=bool(same_menu(prior, image)),
                   similar=similar(menu_vector(prior), vector), target_present=bool(match), same_point=match == point,
                   ambiguous=reason == "ambiguous")


def replay_frame(job, quest, raw, *, previous=()):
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
    if transfer["prior_transfer"]:
        edge = memory.entries[step[-1]][1]
        transfer["prior_views"] = list(_prior_views(previous, image, vector, edge, step[3]))
    if quest.event:
        siblings = {k: v for k, v in memory.entries.items() if k[0] == "sibling"}
        transfer["sibling_links"] = len(siblings)
        transfer["sibling_match"] = bool(entry_tap(siblings, vector, image))
    elif quest in CATALOGUE.values():
        rows = VisualTransition.active(job.tenant, version=memory.version).filter(
            verified__lt=job.created).exclude(scope__in=memory._scopes(V08Route.shared_key))
        expanded = entry_examples(rows, job.tenant, quest, len(vector), scroll_scopes=_ordinary(memory))
        transfer["via_scroll"] = len(expanded.keys() - memory.entries.keys())
        memory.entries = expanded
        vote = entry_tap(expanded, vector, image)
        probe = memory.recommend(V08Route.shared_key, vector, screen=image)
        transfer["scroll_vote"] = vote[3] if vote else None
        transfer["scroll_entry"] = probe[3] if probe and probe[-1][0] == "entry" else None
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
