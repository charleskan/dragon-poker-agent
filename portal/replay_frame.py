from collections import Counter
import json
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


def _tier_reference(job_ids, q, token, info, memory, tiers):
    from .models import ScreenIncident
    from .scan_cache import tier_name
    from .scan_stars import badge_rows
    from .screen_api import _has_image
    from .vmos_route import V08Identity

    refs = ScreenIncident.objects.filter(_has_image(), job_id__in=job_ids, phase="selection").order_by("pk")
    ranks = [tier_name(t.difficulty).rpartition(" ")[2] for t in tiers]
    identity = V08Identity(memory.signature)
    for ref in refs.select_related("job")[:4]:
        if (len(ref.screenshot) > MAX_IMAGE_BYTES or ref.job.detail.get("reuse_truncated")
                or not ref.job.created <= ref.created <= ref.job.updated):
            continue
        taps = [d for d in ref.decisions if d.get("target") == "$difficulty"]
        if len(taps) != 1 or taps[0].get("count") != 1 or taps[0].get("round") != 1:
            continue
        tap = taps[0]
        kind = {"model": "model_verified", "replay": "replay_verified"}.get(tap.get("source"))
        trace = ref.job.detail.get("reuse_trace", [])
        if not kind or sum(d.get("key") == token and d.get("kind") == kind and d.get("action") == "tap"
                           and d.get("round") == 1 for d in trace) != 1:
            continue
        image = cv.imdecode(np.frombuffer(ref.screenshot, np.uint8), cv.IMREAD_COLOR)
        if image is None or image.shape != (1200, 540, 3) or not identity.owns(image):
            continue
        rows = badge_rows(image)
        if [rank for _, rank in rows] != ranks:
            continue
        gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
        point, reason = match_target(gray, info)
        y = rows[tiers.index(q)][0]
        if (point and not reason and (round(point[0]*.54), round(point[1]*1.2)) == (tap.get("x"), tap.get("y"))
                and 273 <= tap["x"] < 531 and y - 35 <= tap["y"] <= y + 11):
            return gray[y-35:y+12, 273:531], ref.pk, ref.job.updated


def _tier_visual(first, second, *, stars=False):
    from .targets import _detail, _same_strokes

    for top, end, left, right, part in ((0, 22, 0, 146, "main"), (0, 22, 146, 258, "subtitle"),
                                        (23, 47, 0, 258, "stars")):
        if not stars and part == "stars":
            break
        a, b = first[top:end, left:right], second[top:end, left:right]
        if (a.shape != (end-top, right-left) or a.shape != b.shape or not np.ptp(a)
                or cv.matchTemplate(a, b, cv.TM_CCOEFF_NORMED)[0, 0] < .94
                or not _same_strokes(b, _detail(a), "$difficulty")):
            return part


def _tier_sources(job, memory, history, tiers, gray, badges, costs, pairs):
    from .scan_cache import tier_name
    from .targets import _decode, binding

    scopes = {memory._scopes(V08Route.shared_key, quest=q)[0]: q for q in tiers}
    rows = VisualTransition.active(job.tenant, version=memory.version).filter(
        scope__in=scopes, action="tap", consecutive_failures=0, expires_at=memory.quest.until,
        knowledge__target="$difficulty", knowledge__example=digest(memory.quest.jp))
    teachers, source_jobs = {}, {}
    jobs = history.filter(action="run", active=False, result="success", detail__count=1,
                          detail__done=1, detail__id__in=[q.key for q in tiers]).order_by("created")
    for pk, stage, trace, end in jobs.values_list("pk", "detail__id", "detail__reuse_trace", "updated"):
        for item in trace or ():
            if not isinstance(item, dict) or item.get("round") != 1 or item.get("action") != "tap":
                continue
            key = stage, item.get("key")
            source_jobs.setdefault(key, []).append(pk)
            if item.get("kind") == "model_verified":
                teachers.setdefault(key, end)
    for row in rows.select_related("knowledge").order_by("-verified")[:32]:
        q = scopes[row.scope]
        edge = row.knowledge
        if edge.bound != binding("$difficulty", q) or not edge.template:
            continue
        key = (row.scope, row.cue, row.action, row.successor)
        token = digest(json.dumps([str(job.tenant_id), memory.version, key], separators=(",", ":")))[:32]
        taught = teachers.get((q.key, token))
        if not taught:
            continue
        info = dict(template=bytes(edge.template), offset=edge.offset,
                    variation=bytes(edge.variation or b""), target=edge.target)
        point, reason = match_target(gray, info)
        y = badges[q.key]
        tap = (round(point[0]*.54), round(point[1]*1.2)) if point else None
        aligned = bool(tap and 273 <= tap[0] < 531 and y - 35 <= tap[1] <= y + 11)
        source = dict(stage=q.key, key=token, taught=taught, verified=row.verified,
                      prior=taught < job.created and row.verified < job.created,
                      located=bool(point), aligned=aligned, match=reason or "exact")
        if not aligned or reason:
            yield source
            continue
        l, t, r, b = bounds(info, point)
        left, top = round(l*.54), round(t*1.2)
        current = gray[y-35:y+12, 273:531]
        source["coverage"] = left <= 273 and top <= y-35 and round(r*.54) >= 531 and round(b*1.2) >= y+12
        if source["coverage"]:
            sample = _decode(info["template"])[y-35-top:y+12-top, 273-left:531-left]
        elif job.action == "events":
            yield dict(source, decline="coverage")
            continue
        else:
            ref = _tier_reference(source_jobs[q.key, token], q, token, info, memory, tiers)
            if not ref:
                yield dict(source, decline="coverage")
                continue
            sample, source["receipt"], end = ref
            source["prior"] &= end < job.created
        decline = _tier_visual(sample, current, stars=True)
        if decline or not costs[q.key]:
            yield dict(source, decline=decline or "cost")
            continue
        source["visual"] = True
        base = tier_name(q.difficulty).rpartition(" ")[0]
        for other in tiers:
            if other == q or not base or tier_name(other.difficulty).rpartition(" ")[0] != base:
                continue
            dest = badges[other.key]
            mismatch = _tier_visual(current, gray[dest-35:dest+12, 273:531])
            pair = dict(key=token, stage=other.key, posthoc=not source["prior"])
            if mismatch or not costs[other.key]:
                pair["decline"] = mismatch or "cost"
            else:
                pair["point"] = [tap[0], tap[1] + dest - y]
            pairs.append(pair)
        yield source


def _tier_probe(job, memory, history, frame, gray):
    from drapo.linux_ocr import read
    from .cloud_vision import event_quests
    from .scan_cache import tier_name
    from .scan_stars import badge_rows
    from .vmos_route import V08Identity

    quest = memory.quest
    data = job.tenant.activities
    if not quest.vmos_event or not memory.version or not isinstance(data, dict) or data.get("build") != memory.version:
        return dict(unknown="catalogue")
    if not memory.signature or not V08Identity(memory.signature).owns(frame):
        return dict(unknown="role")
    tiers = sorted((q for q in event_quests(data, vmos=True) if q.jp == quest.jp and q.until == quest.until),
                   key=lambda q: q.row)
    names = [tier_name(q.difficulty).rpartition(" ") for q in tiers]
    ranks = [rank for _, _, rank in names]
    rows = badge_rows(frame)
    if (quest.key not in {q.key for q in tiers} or not rows or len(set(ranks)) != len(tiers)
            or any(b[0] - a[0] < 47 for a, b in zip(rows, rows[1:]))
            or [rank for _, rank in rows] != ranks):
        return dict(unknown="badge_page", badges=len(rows), tiers=len(tiers))
    badges = {q.key: y for q, (y, _) in zip(tiers, rows)}
    result = dict(rows=[], pairs=[])

    def labels(right):
        crop = frame[185:1098, 252:right]
        lines = read(cv.imencode(".png", crop)[1].tobytes())
        return [(re.sub(r"[\W_]", "", r["text"]), 185 + r["y"] * len(crop) / 1200) for r in lines]

    amounts = labels(419) + labels(540)
    costs = {}
    for q, (_, _, badge) in zip(tiers, names):
        y = badges[q.key]
        prices = {int(m[1]) for text, top in amounts if 5 < top - y < 36
                  and (m := re.fullmatch(r"STP(?:最大)?([0-9]+)消費(?:全[0-9]+戦)?", text))}
        costs[q.key] = prices == {q.stp}
        result["rows"].append(dict(stage=q.key, badge=badge, cost=costs[q.key]))
    result["sources"] = list(_tier_sources(job, memory, history, tiers, gray, badges, costs, result["pairs"]))
    result["sources"].sort(key=lambda s: (not s.get("visual"), not s["aligned"], not s["prior"]))
    result["pairs"].sort(key=lambda p: ("point" not in p, p["posthoc"]))
    if not any("point" in pair for pair in result["pairs"]):
        result["unknown"] = "no_pair" if result["sources"] else "no_teacher"
    return result


def replay_frame(job, quest, raw, *, previous=(), history=None, compare=False):
    frame = normalize(cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_COLOR))
    image = menu_image(frame)
    vector = menu_vector(image)
    gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
    goals = V08Route.goals(job.detail)
    memory = Memory(job.tenant, {}, quest, goals=goals)
    result = {}
    if history is not None and (job.action == "run" or compare):
        began = monotonic()
        try:
            probe = _tier_probe(job, memory, history, frame, gray)
        except TimeoutExpired:
            probe = dict(unknown="ocr_timeout")
        except (OSError, ValueError, CalledProcessError, cv.error):
            probe = dict(unknown="unavailable")
        elapsed = round(1000 * (monotonic() - began))
        if compare:
            sources, pairs, levels = probe.get("sources", []), probe.get("pairs", []), probe.get("rows", [])
            counts = Counter(s["match"] for s in sources if s["match"] in ("exact", "target_missing", "ambiguous", "adaptive"))
            counts.update("reject_" + s["decline"] for s in sources + pairs
                          if s.get("decline") in ("coverage", "main", "subtitle", "stars", "cost"))
            return dict(retrospective_only=True, comparison=dict(
                counts, elapsed_ms=elapsed, unknown=probe.get("unknown"), stars=len(levels),
                costs=sum(r["cost"] for r in levels), templates=len(sources),
                aligned=sum(s["aligned"] for s in sources),
                covered=sum(bool(s.get("coverage")) for s in sources),
                visual=sum(bool(s.get("visual")) for s in sources),
                candidates=sum("point" in p for p in pairs)))
        result["tier_probe"] = dict(probe, elapsed_ms=elapsed)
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
