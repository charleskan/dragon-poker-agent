from copy import deepcopy
from datetime import datetime
from hashlib import sha256
import re

import cv2 as cv

from .menus import normalize
from .models import Tenant

_STARS = r"[^\W\d_]?★[0-9]+(?:\s*[^\W\d_]?★[0-9]+)*"
_RANK = re.compile(rf"(?<!\S)(?:\(({_STARS})\)|（({_STARS})）|({_STARS}))\Z")


def tier_name(text):
    name = text.strip()
    match = _RANK.search(name)
    if not match:
        return name
    rank = "".join(match.group(match.lastindex).split())
    return (name[:match.start()].rstrip() + " " + rank).strip()


def tier_key(report, level):
    return report["title"].strip(), report.get("until"), tier_name(level["name"])


def fingerprint(image):
    body = normalize(image)[142:1098]
    blocks = cv.resize(body, (135, 239), interpolation=cv.INTER_AREA)
    return sha256((cv.add(blocks, (8, 8, 8)) // 16).tobytes()).hexdigest()


def _label(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value.strip()


def _public(report):
    until = report.get("until")
    if until is not None and datetime.fromisoformat(until).tzinfo is None:
        raise ValueError
    levels = []
    if not isinstance(report["levels"], list):
        raise ValueError
    for level in report["levels"]:
        cost = level.get("stp")
        if cost is not None and (type(cost) is not int or cost < 0):
            raise ValueError
        levels.append(dict(name=_label(level["name"]), stp=cost, access="unknown"))
    return dict(title=_label(report["title"]), until=until, levels=levels)


def conflicting_tiers(reports):
    prices = {}
    for report in reports:
        for level in report["levels"]:
            if level.get("stp") is not None:
                prices.setdefault(tier_key(report, level), set()).add(level["stp"])
    return {key for key, values in prices.items() if len(values) > 1}


def _pages(data):
    if not isinstance(data, dict):
        return
    for key, reports in data.items():
        if not isinstance(reports, list):
            continue
        try:
            page = [_public(report) for report in reports]
            if not conflicting_tiers(page):
                yield key, page
        except (AttributeError, KeyError, TypeError, ValueError):
            continue


class ScanCache:
    def __init__(self, tenant, version, prior):
        saved = prior.get("scanCache") if version and prior.get("build") == version else None
        if not isinstance(saved, dict):
            saved = {}
        self.local = dict(_pages(saved.get("pages")))
        self.pending = dict(_pages(saved.get("pending")))
        self.visited = self.local.keys() & saved.get("visited", [])
        self.shared = {}
        if version and tenant.provider == "vmos" and tenant.enabled:
            peers = Tenant.objects.filter(provider="vmos", enabled=True, activities__build=version).exclude(
                pk=tenant.pk).order_by("-activities__at").values_list("activities__scanCache__pages", flat=True)
            for pages in peers.iterator():
                for key, reports in _pages(pages):
                    self.shared.setdefault(key, reports)

    def is_public(self, key):
        return key not in self.local and key not in self.pending and key in self.shared

    def lookup(self, key):
        if key not in self.pending:
            return deepcopy(self.local.get(key, self.shared.get(key)))

    def reread(self, key):
        self.visited.discard(key)
        self.local.pop(key, None)
        self.pending[key] = []

    def observe(self, key, report=None):
        if key not in self.pending:
            self.pending[key] = self.local.pop(key) if key in self.visited else []
            self.visited.discard(key)
        if report is not None:
            public = _public(report)
            if public not in self.pending[key]:
                self.pending[key].append(public)

    def finish_screen(self, key):
        self.observe(key)
        self.local[key] = self.pending.pop(key)
        self.visited.add(key)

    def snapshot(self, complete=False):
        if complete:
            data = dict(pages={k: v for k, v in self.local.items() if k in self.visited})
        else:
            data = dict(pages=self.local, pending=self.pending, visited=sorted(self.visited))
        return dict(scanCache=deepcopy(data))
