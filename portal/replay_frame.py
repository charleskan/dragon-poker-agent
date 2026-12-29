from collections import Counter
import re
from subprocess import CalledProcessError, TimeoutExpired
from time import monotonic

import cv2 as cv
import numpy as np
from django.utils import timezone

from drapo.quests import CATALOGUE
from .entry import entry_tap
from .jev_menu import menu_image
from .menus import normalize
from .models import VisualTransition
from .screen_log import MAX_IMAGE_BYTES
from .targets import bounds, common_taps, digest, match_target
from .visual_memory import Memory, menu_vector, similar
from .vmos_observer import same_menu
from .vmos_route import V08Route


def scan_sources(tenant):
    from hashlib import sha256
    from .game_memory import game_version
    from .visual_memory import _SCREEN

    version = game_version(tenant)
    data = tenant.activities
    if tenant.provider != "vmos" or not version or not isinstance(data, dict) or data.get("build") != version:
        return []
    cache = data.get("scanCache")
    if not isinstance(cache, dict) or not isinstance(cache.get("pages"), dict):
        return []
    memory = Memory(tenant, {}, goals=("events",))
    scopes = {memory._scopes(f"events:public:{key}:0")[0] for key, reports in cache["pages"].items() if reports == []}
    rows = VisualTransition.active(tenant, version=version).filter(
        scope__in=scopes, scope__startswith="g:", action="tap", consecutive_failures=0)
    links, path = {}, []
    for row in rows.filter(knowledge__target__gt="").select_related("knowledge"):
        edge = row.knowledge
        if len(row.vector) != _SCREEN + 4 or not edge.template or edge.target.startswith("$"):
            continue
        vector = bytes(row.vector)[:-4]
        info = dict(target=edge.target, offset=edge.offset, template=bytes(edge.template))
        links.setdefault(row.successor, []).append((vector, info, row.verified))
    frontier = [("event_list", 1, None)]
    while frontier:
        dest, depth, at = frontier.pop()
        for vector, edge, verified in links.pop(dest, ()):
            stamp = max(at, verified) if at else verified
            path.append((depth, vector, edge, stamp))
            frontier.append(("#" + sha256(vector).hexdigest()[:23], depth+1, stamp))
    return path


def scan_match(path, frame, created):
    image = menu_image(normalize(frame))
    vector = menu_vector(image)
    gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    match = {}
    for depth, source, edge, stamp in path:
        if not similar(source, vector, whole=True):
            continue
        point, reason = match_target(gray, edge)
        if reason == "ambiguous" or point and match:
            return {}
        if point:
            match = dict(scan_depth=depth, scan_point=point, scan_prior=stamp < created)
    return match


def _transfer(job, memory, gray, vector):
    rows = VisualTransition.active(job.tenant, version=memory.version).filter(
        scope__startswith="g:", action="tap", knowledge__bound="common", knowledge__example__gt="",
    ).exclude(scope__in=memory._scopes(V08Route.shared_key))
    totals = Counter()
    events, matches, pages = set(), set(), []
    linked = []
    ordinary = {memory._scopes(V08Route.shared_key, quest=q)[0]: digest(q.jp)
                for q in CATALOGUE.values() if not q.event}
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


def _tier_regions(before, after, old_y, new_y, x, dy):
    from .targets import _detail, _same_strokes

    result = {}
    for name, left, right, top, bottom in (("main", 273, 419, -35, -13), ("subtitle", 419, 531, -35, -13),
                                            ("badge", 273, 531, -12, 12), ("touch", x-8, x+8, dy-8, dy+8)):
        a = before[old_y+top:old_y+bottom, left:right]
        b = after[new_y+top:new_y+bottom, left:right]
        result[name] = bool(a.shape == (bottom-top, right-left) and a.shape == b.shape and np.ptp(a)
                            and cv.matchTemplate(a, b, cv.TM_CCOEFF_NORMED)[0, 0] >= .94
                            and _same_strokes(b, _detail(a), "$difficulty"))
    return result


def _tier_page(raw, identity, tiers, ranks):
    from drapo.linux_ocr import read
    from .scan_stars import badge_rows

    frame = cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_COLOR)
    if frame is None or frame.shape != (1200, 540, 3) or not identity.owns(frame):
        return "role"
    rows = badge_rows(frame)
    if not rows or [rank for _, rank in rows] != ranks or any(b[0] - a[0] < 47 for a, b in zip(rows, rows[1:])):
        return "badge_page"
    amounts = []
    for right in (419, 540):
        crop = frame[185:1098, 252:right]
        for r in read(cv.imencode(".png", crop)[1].tobytes()):
            match = re.fullmatch(r"STP(?:最大)?([0-9]+)消費(?:全[0-9]+戦)?", re.sub(r"[\W_]", "", r["text"]))
            if match:
                amounts.append((int(match[1]), 185 + r["y"] * len(crop) / 1200))
    costs = {q.key: {n for n, top in amounts if 5 < top - y < 36} == {q.stp}
             for q, (y, _) in zip(tiers, rows)}
    return cv.cvtColor(frame, cv.COLOR_BGR2GRAY), {q.key: y for q, (y, _) in zip(tiers, rows)}, costs


def compare_tiers(tenant, quest, raw, created, *, reference=None, sample=None, tap=None):
    from .cloud_vision import event_quests
    from .game_memory import game_version
    from .scan_cache import tier_name
    from .vmos_route import V08Identity

    began = monotonic()
    stats = dict(candidates=0, historical_version_verified=False, historical_expiry_verified=False)
    if reference is not None:
        stats["posthoc"] = reference.created > created
        stats["reference_complete_before"] = reference.job.updated < created

    def finish(reason=None):
        if reason:
            stats["unknown"] = reason
        stats["elapsed_ms"] = round(1000 * (monotonic() - began))
        return dict(retrospective_only=True, comparison=stats)

    data = tenant.activities
    if not data.get("build") or data["build"] != game_version(tenant):
        return finish("catalogue")
    tiers = sorted((q for q in event_quests(data, vmos=True) if q.jp == quest.jp and q.until == quest.until),
                   key=lambda q: q.row)
    names = {q.key: tier_name(q.difficulty).rpartition(" ") for q in tiers}
    ranks = [names[q.key][2] for q in tiers]
    if not ranks or len(set(ranks)) != len(tiers) or len({q.row for q in tiers}) != len(tiers):
        return finish("catalogue")
    if not tenant.signature:
        return finish("role")
    try:
        identity = V08Identity(tenant.signature)
        current = _tier_page(raw, identity, tiers, ranks)
        if isinstance(current, str):
            return finish(current)
        after, now, costs = current
        stats.update(stars=len(now), costs=sum(costs.values()))
        if reference is None:
            return finish("reference_required")
        source = reference.job.detail.get("id")
        if (source not in names or source == quest.key or not names[source][0]
                or names[source][0] != names[quest.key][0]):
            return finish("stage")
        earlier = _tier_page(sample, identity, tiers, ranks)
        if isinstance(earlier, str):
            return finish("reference_" + earlier)
        before, old, prices = earlier
        x, dy = tap["x"], tap["y"] - old[source]
        stats["source_inside"] = 273 <= x < 531 and -35 <= dy <= 11
        if not stats["source_inside"]:
            return finish("source_point")
        translated = now[quest.key] + dy
        stats["target_inside"] = sum(y-35 <= translated <= y+11 for y in now.values()) == 1 and (
            now[quest.key]-35 <= translated <= now[quest.key]+11)
        for name, key in (("source", source), ("target", quest.key)):
            stats[name] = dict(_tier_regions(before, after, old[key], now[key], x, dy),
                               reference_cost=prices[key], current_cost=costs[key])
        if not stats["target_inside"]:
            return finish("target_point")
        if not all(all(stats[name].values()) for name in ("source", "target")):
            return finish("row_mismatch")
        stats["candidates"] = 1
        return finish()
    except TimeoutExpired:
        return finish("ocr_timeout")
    except (OSError, ValueError, CalledProcessError, cv.error):
        return finish("unavailable")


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
        eligible = ambiguous = context_ambiguous = context_located = 0
        located = []
        for key, edge in memory.edges.items():
            if not edge.get("template") or not memory._active_edge(goal, key, now):
                continue
            eligible += 1
            point, reason = match_target(gray, edge)
            if reason == "ambiguous":
                ambiguous += 1
                context_ambiguous += int(key in context)
            elif point:
                located.append((edge, point))
                context_located += int(key in context)
            if not point and key not in route:
                continue
            label = edge.get("target")
            if label not in ("$event", "$difficulty", "$deck", "$sp"):
                label = "named" if label else "unnamed"
            box = tuple(map(round, bounds(edge, point))) if point else None
            candidates[(label, point, box, reason, key in context, key in route)] += 1
        agreement = "single" if located else "none"
        if len(located) > 1:
            agreement = "common" if common_taps(located) else "conflict"
        result[name] = dict(action=step[0] if step else None, point=step[3] if step else None,
                            miss=memory.last_miss, source_count=len(context), route_count=len(route),
                            eligible_templates=eligible, ambiguous_templates=ambiguous, context_ambiguous=context_ambiguous,
                            located_templates=len(located), context_located=context_located,
                            distinct_points=len({p for _, p in located}), tap_agreement=agreement,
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
