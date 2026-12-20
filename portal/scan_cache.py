"""Build-scoped catalogue observations. Store fingerprints and public facts only."""
from copy import deepcopy
from datetime import datetime
from hashlib import sha256

import cv2 as cv

from .menus import normalize
from .models import Tenant


def fingerprint(image):
    # Exclude the changing player HUD and bottom controls. Average small blocks
    # before quantizing so a changed digit still matters on a large static page.
    body = normalize(image)[142:1098]
    blocks = cv.resize(body, (135, 239), interpolation=cv.INTER_AREA)
    return sha256((cv.add(blocks, (8, 8, 8)) // 16).tobytes()).hexdigest()


def _label(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value.strip()


def _public(report):
    # Rebuild on both write and read. Never propagate another player's access,
    # annotations, coordinates, or other fields added to an observation.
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


def _pages(data):
    if not isinstance(data, dict):
        return
    for key, reports in data.items():
        if not isinstance(reports, list):
            continue
        try:
            yield key, [_public(report) for report in reports]
        except (AttributeError, KeyError, TypeError, ValueError):
            # Even one bad entry requires rereading the entire page.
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
        """None requires a read. An empty list is a known navigation screen."""
        if key not in self.pending:
            return deepcopy(self.local.get(key, self.shared.get(key)))

    def observe(self, key, report=None):
        if key not in self.pending:
            self.pending[key] = self.local.pop(key) if key in self.visited else []
            self.visited.discard(key)
        if report is not None:
            public = _public(report)
            if public not in self.pending[key]:
                self.pending[key].append(public)

    def finish_screen(self, key):
        """Publish only after the agent finished reporting this view."""
        self.observe(key)
        self.local[key] = self.pending.pop(key)
        self.visited.add(key)

    def snapshot(self, complete=False):
        if complete:
            data = dict(pages={k: v for k, v in self.local.items() if k in self.visited})
        else:
            data = dict(pages=self.local, pending=self.pending, visited=sorted(self.visited))
        return dict(scanCache=deepcopy(data))
