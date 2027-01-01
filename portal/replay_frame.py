import json
from collections import Counter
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
from .targets import binding, bounds, common_taps, digest, match_target
from .visual_memory import Memory, menu_vector, similar
from .vmos_observer import same_menu
from .vmos_route import V08Route


def _current_button(tenant, image):
    from types import SimpleNamespace
    from .game_memory import game_version, hints_enabled
    from .settlement import central_next_point, next_consensus, result_buttons
    from .vmos_route import V08Identity

    version = game_version(tenant)
    if (tenant.provider != "vmos" or not tenant.enabled or tenant.removing or not version
            or not tenant.signature or not V08Identity(tenant.signature).owns(image)):
        return "unavailable", None, None
    context = SimpleNamespace(version=version, signature=tenant.signature, quest=None, game=True)
    scopes = Memory._scopes(context, V08Route.results_key)
    rows = VisualTransition.active(tenant, version=version).filter(
        scope__in=scopes, action="tap", consecutive_failures=0, knowledge__isnull=False)
    candidates = []
    for row in rows.select_related("knowledge"):
        edge = row.knowledge
        if not edge.template:
            continue
        info = dict(template=bytes(edge.template), variation=bytes(edge.variation or b""),
                    target=edge.target, offset=edge.offset, bound=edge.bound)
        candidates.append((info, row.successor))
    matches, shared = result_buttons(menu_image(image), candidates)
    if matches == []:
        return "missing", None, None
    if not shared:
        return "ambiguous", None, None
    destinations = {dest for info, point, dest in matches if point in shared and info["target"] == "次へ"}
    status = "next_menu" if "menu" in destinations else "next" if destinations else "other"
    if status != "next_menu":
        return status, None, None
    if not hints_enabled():
        return status, None, "disabled"
    match, reason = next_consensus(matches, shared)
    if not match:
        return status, None, reason
    return status, "central" if central_next_point(match[1]) else "shifted", None


def _split_status(tenant, image):
    from drapo.trial import RETURN_PRE_STATES, SPLIT_REVIEW
    from .result_return import _split_rejection
    from .settlement import split_candidate

    match, state = split_candidate(Memory(tenant, {}), image)
    if not match:
        return dict(split_current_only=state)
    diagnostic = {}
    reason = _split_rejection(image, match[1], diagnostic=diagnostic)
    guard = "pre_" + reason if reason else "ready"
    result = dict(split_current_only=state,
                  split_guard_current_only=guard if guard == "ready" or guard in RETURN_PRE_STATES else "pre_error")
    if state == "matched" and reason in ("symbol", "symbol_joined"):
        result.update({k: diagnostic[k] for k, choices in SPLIT_REVIEW.items()
                       if type(diagnostic.get(k)) is str and diagnostic[k] in choices})
    return result


def replay_outcome(raw, tenant):
    from .screen_log import _resource_anchor
    from .vmos_panels import caption_bands, caption_candidate, caption_views, qualified_caption, reward_evidence, seen

    start = monotonic()
    try:
        color = cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_COLOR)
    except cv.error:
        return None
    if color is None or color.shape != (1200, 540, 3):
        return None
    bands = tuple(caption_bands(cv.cvtColor(color, cv.COLOR_BGR2GRAY)))
    extra = dict(caption_direction="none", caption_qualified=False)
    try:
        extra["resource_anchor"] = bool(_resource_anchor(color))
    except Exception:
        pass
    best = max(caption_candidate(color), key=lambda item: item[0], default=None)
    if best is None:
        flat, angled = map(caption_views, bands)
    else:
        try:
            flat, angled = (caption_views(band, strict=True) for band in bands)
        except Exception:
            extra["caption_qualified"] = None
            flat, angled = map(caption_views, bands)
    words = set(flat + angled) - {"unknown"}
    verdict = "unknown"
    if len(words) == 1 and any(a == b and a in words for a, b in (flat, angled)):
        verdict = words.pop()
    if best is not None:
        score, band = best
        straight = band.shape == bands[0].shape
        a, b = flat if straight else angled
        extra.update(caption_direction="flat" if straight else "angled", caption_score=round(float(score), 6),
                     caption_verdict=verdict if a == b == verdict else "unknown")
        if extra["caption_verdict"] in ("clear", "defeat"):
            from .diagnostic_image import image_safety
            try:
                rejection = {}
                safety = image_safety(color, caption=True, rejection=rejection)
                label = rejection.get("reason", safety) if safety == "blocked" else safety
                if label in ("safe", "hud_unreadable", "fields", "sensitive", "symbol_only", "unreadable", "blocked"):
                    extra["caption_safety"] = label
                if extra["caption_qualified"] is not None:
                    extra["caption_qualified"] = qualified_caption(color, band, extra["caption_verdict"], safety)
            except Exception:
                extra["caption_qualified"] = None
    began = monotonic()
    rewards = reward_evidence(color)
    rewards["elapsed_ms"] = round(1000*(monotonic()-began))
    single = seen(color, "results")
    try:
        button, position, reason = _current_button(tenant, color)
    except Exception:
        button, position, reason = "unavailable", None, None
    panel = rewards["panel"]
    if not panel and not single and position == "shifted":
        try:
            extra.update(_split_status(tenant, color))
        except Exception:
            extra["split_current_only"] = "unavailable"
    if panel and reason and not single:
        extra["alternate_next_rejection"] = reason
    return dict(gray=flat[0], contrast=flat[1], angled_gray=angled[0], angled_contrast=angled[1],
                verdict=verdict, rewards=rewards, results_seen=single, button_current_only=button if panel else "unavailable",
                alternate_next_current_only=panel and not single and position is not None,
                central_next_current_only=panel and single and position == "central",
                next_after_results_current_only=not panel and position is not None,
                next_after_results_position=position if not panel and position else "unavailable", **extra,
                elapsed_ms=round(1000*(monotonic()-start)))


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


def _transfer(job, memory, gray, vector, image):
    from .cloud_vision import event_quests
    from .vmos_panels import BOXES, seen

    rows = VisualTransition.active(job.tenant, version=memory.version).filter(
        scope__startswith="g:", action="tap", knowledge__bound="common", knowledge__example__gt="",
    ).exclude(scope__in=memory._scopes(V08Route.shared_key))
    totals = Counter()
    events, matches, pages = set(), set(), []
    linked = []
    quest, data = memory.quest, job.tenant.activities
    siblings, points = set(), set()
    if quest.vmos_event and memory.version and data.get("build") == memory.version:
        siblings = {memory._scopes(V08Route.shared_key, quest=q)[0] for q in event_quests(data, vmos=True)
                    if q.jp == quest.jp and q.until == quest.until and q.difficulty != quest.difficulty}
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
            if (row.scope in siblings and edge.example == digest(quest.jp)
                    and row.expires_at == quest.until and not row.consecutive_failures):
                points.add((round(point[0] * .54), round(point[1] * 1.2)))
    boxes = [BOXES[name][1] for name in ("depart", "depart_414") if points and seen(image, name)]
    hits = sum(any(x <= px < x+w and y <= py < y+h for x, y, w, h in boxes) for px, py in points)
    aligned = common_taps([(info, point) for info, point, _ in pages]) if pages else set()
    return dict(totals, events=len(events), matched_events=len(matches),
                sibling_points=len(points), depart_panel=bool(boxes), depart_hits=hits,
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
    transfer = _transfer(job, memory, gray, vector, image)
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


def _teacher_key(memory, teacher, context, now):
    trace = teacher.detail.get("reuse_trace")
    if (teacher.detail.get("reuse_truncated") is not False or not isinstance(trace, list)
            or not all(type(row) is dict and type(row.get("round")) is int for row in trace)):
        return
    goal = V08Route.shared_key
    scope = memory._scopes(goal)[0]
    found = []
    for key in context:
        edge = memory.edges.get(key)
        history = memory.history[key]
        if (key[0] != scope or key[2] != "tap" or key in memory.borrowed or not edge or not edge.get("template")
                or edge.get("target") != "$difficulty" or edge.get("bound") != binding("$difficulty", memory.quest)
                or edge.get("example") != digest(memory.quest.jp) or history.expires_at != memory.quest.until
                or history.streak or not teacher.created <= history.verified <= teacher.updated
                or not memory._active_edge(goal, key, now)):
            continue
        token = digest(json.dumps([str(memory.tenant.pk), memory.version, key], separators=(",", ":")))[:32]
        rows = [r for r in trace if r.get("key") == token]
        if rows == [dict(round=1, key=token, kind="model_verified", action="tap")]:
            found.append(key)
    if len(found) == 1:
        return found[0]


def replay_template(job, quest, raw, *, teacher, tap, proposal, sent):
    from .vmos_route import V08Identity

    try:
        identity = V08Identity(job.tenant.signature)
        images = []
        for data in (raw, proposal, sent):
            image = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
            if image is None or image.shape != (1200, 540, 3) or not identity.owns(image):
                return
            images.append(menu_image(image))
        image, before, delivered = images
        vector = menu_vector(image)
        goal = V08Route.shared_key
        memory = Memory(job.tenant, {}, quest, goals=V08Route.goals(job.detail))
        memory.refresh(verified_before=job.created)
        teacher_context = memory._context(goal, menu_vector(before), page=True)[2]
        now = timezone.now()
        key = _teacher_key(memory, teacher, teacher_context, now)
        if key is None:
            return
        context = set(memory._context(goal, vector, page=True)[2])
        route = memory._route(goal, context, now)
        if route and route != {key}:
            return
        edge = memory.edges[key]
        point, _ = match_target(cv.cvtColor(before, cv.COLOR_BGR2GRAY), edge)
        x, y = tap["x"], tap["y"]
        if (not point or (round(point[0]*.54), round(point[1]*1.2)) != (x, y)
                or memory.points.get(key) != (round(x*1000/540), round(y*1000/1200))):
            return
        left, top, right, bottom = (round(n*s) for n, s in zip(bounds(edge, point), (.54, 1.2, .54, 1.2)))
        if not (0 <= left <= x < right <= 540 and 96 <= top <= y < bottom <= 1176):
            return
        gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
        result = dict(route="unique" if route else "route_unavailable", teacher_in_context=key in context)
        for name, source in (("original", None), ("proposal", before), ("sent", delivered)):
            candidate = edge
            if source is not None:
                crop = cv.cvtColor(source[top:bottom, left:right], cv.COLOR_BGR2GRAY)
                if not np.ptp(crop):
                    return
                candidate = dict(edge, template=cv.imencode(".png", crop)[1].tobytes())
            hit, reason = match_target(gray, candidate)
            if not hit and reason not in ("target_missing", "ambiguous"):
                return
            match = ("same_point" if hit == point else "other_point") if hit else reason
            memory.edges[key] = candidate
            try:
                step = memory.recommend(goal, vector, screen=image)
            finally:
                memory.edges[key] = edge
            if not step:
                recommendation = "miss"
            elif step[-1] != key:
                recommendation = "other_edge"
            else:
                recommendation = "same_point" if step[3] == point else "other_point"
            result[name] = dict(match=match, recommendation=recommendation)
        return dict(retrospective_only=True, template=result)
    except (cv.error, ValueError, TypeError, OverflowError):
        return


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
