from datetime import datetime
from hashlib import sha256
import json
import re

from django.db import DatabaseError
from django.utils import timezone

from drapo import jev, vision_agent
from drapo.quests import CATALOGUE, Quest
from .game_memory import game_version, hints_enabled, stage_key
from .models import StageKnowledge, VisualTransition
from .scan_cache import ScanCache
from .targets import digest


def _encode(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, memoryview)):
        return sha256(value).hexdigest()
    raise TypeError


def _fingerprint(*values):
    return sha256(json.dumps(values, default=_encode, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode()).hexdigest()


def _transition(row):
    edge = getattr(row, "knowledge", None)
    return _fingerprint(row.scope, row.cue, row.action, row.successor, row.vector, row.verified, row.expires_at,
                        row.success_count, row.failure_count, row.consecutive_failures,
                        edge and (edge.subject, edge.relation, edge.object, edge.target, edge.bound, edge.example,
                                  edge.template, edge.variation, edge.offset, edge.duration_ms))


def _scan(runner, start, examples, stages, bindings):
    from .cloud_vision import event_quests
    from .vmos_scan import scan_family

    version = start["game_version"]
    prior = runner.tenant.activities
    if prior.get("build") != version:
        prior = {}
    cache = ScanCache(runner.tenant, version, prior)
    pages = cache.local, cache.pending, cache.shared
    quests = [q for q in runner.quests.values() if q.event]
    catalogue = {scan_family(q.jp) for q in quests}
    known = {scan_family(q.jp) for q in CATALOGUE.values() if q.event}
    specific = {scan_family(q.jp) for q in CATALOGUE.values() if q.event and not q.scanned and not q.vmos_event}
    saved = list(event_quests(prior, vmos=True))
    known.update(scan_family(q.jp) for q in saved)
    cached = {scan_family(q.jp) for q in quests + saved if (q.scanned or q.vmos_event) and q.difficulty}
    cached.update(scan_family(q.jp) for q in quests + saved if stage_key(q) in stages)
    reports = list(prior.get("observations", ()))
    reports.extend(r for data in pages for page in data.values() for r in page)
    for report in reports:
        family = scan_family(report["title"])
        known.add(family)
        if report.get("levels"):
            cached.add(family)
    for title, _, *tiers in prior.get("exploring", ()):
        family = scan_family(title)
        known.add(family)
        if tiers and tiers[0]:
            cached.add(family)
    start.update(scan_cache=_fingerprint(prior, pages, sorted(cache.visited)),
                 seen=[], listed=[], specific=[], cached=[])

    def observe(title, until, levels):
        family = scan_family(title)
        if family in catalogue and family not in start["listed"]:
            start["listed"].append(family)
        end = datetime.fromisoformat(until) if until else None
        cost = any(stage_key(Quest("", title, title, 0, difficulty=level, until=end)) in stages for level in levels)
        if family not in start["cached"] and (family in cached or cost):
            start["cached"].append(family)
        name, event = digest(title), digest("$event"+title)
        bound = ("$event", event) in bindings or ("$difficulty", name) in bindings
        if family not in start["specific"] and (family in specific or bound):
            start["specific"].append(family)
        if family not in start["seen"] and (family in known or cost or not examples.isdisjoint((family, name, event))):
            start["seen"].append(family)

    return cache, observe


def start_memory(runner):
    if getattr(runner, "track_memory", False) is not True:
        return
    try:
        memory = runner.memory
        version = game_version(runner.tenant)
        if (not version or version != memory.version or not memory.game or memory.game.version != version
                or memory.changes or memory.session or memory.game.flushed or "memory_start" in runner.current):
            return
        now = timezone.now()
        rows = (VisualTransition.active(runner.tenant, now, version=version)
                | VisualTransition.active(None, now, version=version, shared=True))
        available, examples, bindings = {}, set(), set()
        for row in rows.select_related("knowledge").order_by("pk").iterator(chunk_size=128):
            available[row.pk] = _transition(row)
            if edge := getattr(row, "knowledge", None):
                examples.update((edge.example, edge.bound))
                if row.action == "tap" and edge.target == "$event":
                    bindings.add((edge.target, edge.bound))
                elif row.action == "tap" and edge.target == "$difficulty" and re.fullmatch("[a-f0-9]{64}", edge.bound):
                    bindings.add((edge.target, edge.example))
        stages = {s.stage: (s.stp, s.pending_stp, s.expires_at, s.updated)
                  for s in StageKnowledge.objects.filter(game_version=version)}
        prior = memory.game.prior
        expected = (prior.stp, prior.pending_stp, prior.expires_at, prior.updated) if prior else None
        if memory.quest and not memory.quest.expired() and stages.get(stage_key(memory.quest)) != expected:
            return
        loaded = dict(memory.cache)
        loaded.update((row.pk, row) for _, _, row in memory.entries.values())
        if any(available.get(pk) != _transition(row) for pk, row in loaded.items()):
            return
        catalogue = [(q.key, q.jp, q.difficulty, q.row, q.stp, q.until) for q in runner.quests.values()]
        start = dict(game_version=version, jev=jev.MODEL, vision=vision_agent.MODEL, hints=hints_enabled(),
                     available=_fingerprint(available, stages, memory.game.hints, catalogue),
                     loaded=_fingerprint([(pk, available[pk]) for pk in sorted(loaded)], sorted(memory.general),
                                         sorted(memory.entries), memory.game.hints, expected))
        if runner.action == "events":
            runner.memory_scan = _scan(runner, start, examples, stages, bindings)
        runner.current["memory_start"] = start
    except (AttributeError, DatabaseError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return
