"""Bounded, per-character visual memory for the Cloud Run worker.

Only confirmed transitions survive a session. The feature extraction, lookup and
candidate checks are offline. On a miss, the shared vision agent may classify the label strips.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import os
from time import monotonic

import cv2 as cv
import numpy as np
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from drapo.registration import Unrecognized
from .models import Tenant, VisualTransition

LIMIT = 128
# A hard ceiling on distinct, billable classifications within one session.
MAX_REQUESTS = 24
PAGES = {
    "start": "game title with Tap Screen",
    "daily_bonus": "daily login bonus with tap to proceed",
    "home": "home lobby with normal and special dungeon buttons",
    "everyone": "choose multiplayer adventure みんなと冒険開始",
    "area": "area selection including 旅立ちエリア",
    "stage": "normal quest rows and STP costs",
    "event_list": "dated event list",
    "collab": "event detail and ダンジョンへ",
    "difficulty": "event difficulty rows with 級 and STP",
    "depart": "dungeon departure with stage, cancel, deck and OK",
    "cards": "card management with deck and SP equipment navigation",
    "deck": "main deck slots",
    "sp": "equipped SP skills",
    "results": "battle results with Next",
    "teammates": "party summary with Next",
    "level_energy": "level up with STP restoration",
    "unknown": "ambiguous, unsafe, unrelated, account, purchase, notices or unsupported",
}


def classify(crops):
    """Only a recognized page can inform a subsequent local check."""
    if os.environ.get("DRAPO_COMPONENT") != "worker":
        raise Unrecognized("視覺服務未啟用。")
    from drapo.vision_agent import VisionError, get_agent

    try:
        page = get_agent().classify(crops, PAGES)
    except VisionError:
        return "unknown"
    return page if type(page) is str and page in PAGES else "unknown"


def embedding(crops):
    """Quantized gradient-orientation histograms, 4 x 8 cells per UI fragment."""
    features = []
    for crop in crops:
        gray = cv.cvtColor(cv.resize(crop, (128, 48), interpolation=cv.INTER_AREA), cv.COLOR_BGR2GRAY)
        dx, dy = (cv.Sobel(gray, cv.CV_32F, x, y) for x, y in ((1, 0), (0, 1)))
        magnitude, angle = cv.cartToPolar(dx, dy)
        bins = np.floor(angle * (8 / np.pi)).astype(np.int32) % 8
        cells = np.arange(4)[:, None].repeat(12, 0) * 8 + np.arange(8)[None, :].repeat(16, 1)
        hist = np.bincount((cells * 8 + bins).ravel(), magnitude.ravel(), minlength=256).reshape(32, 8)
        hist /= np.maximum(1, np.linalg.norm(hist, axis=1)[:, None])
        features.append(np.rint(hist * 255).astype(np.uint8).tobytes())
    return b"".join(features)


def similar(left, right):
    if not left or len(left) != len(right) or len(left) % 256:
        return False
    a, b = [np.frombuffer(v, np.uint8).astype(np.float32).reshape(-1, 256) for v in (left, right)]
    cosine = (a * b).sum(1) / np.maximum(1, np.linalg.norm(a, axis=1) * np.linalg.norm(b, axis=1))
    return bool(np.all(cosine >= .965))


def scope_for(identity, context):
    if not identity:
        return ""
    return sha256(b"hog-v1\0" + bytes(identity.raw) + b"\0" + context.encode()).hexdigest()


@dataclass(frozen=True)
class Evidence:
    scope: str
    cue: str
    action: str
    expected: tuple
    vector: bytes
    expires_at: datetime | None = None


@dataclass
class _Update:
    successes: int = 0
    failures: int = 0
    vector: bytes = b""
    expires_at: datetime | None = None


def purge_expired(now=None):
    now = now or timezone.now()
    return VisualTransition.objects.filter(
        Q(verified__lte=now - timedelta(days=90)) | Q(expires_at__lte=now)
    ).delete()[0]


class Memory:
    def __init__(self, tenant, counts, quest=None):
        from .game_memory import game_version

        self.tenant = tenant
        self.quest = quest
        self.counts = counts
        self.calls = 0
        self.version = None
        self.set_version(game_version(tenant))

    def set_version(self, version):
        """Bind to the actual installation before the first observation."""
        if version == self.version:
            return
        self.version = version
        self.confirmed = {}
        self.streak = {}
        self.pending = None
        self.changes = {}
        self.session = {}
        from .game_memory import GameMemory, ready

        if not ready():
            return
        if self.tenant.provider == "vmos" and self.quest:
            self.game = GameMemory(self)
        rows = VisualTransition.active(self.tenant, version=version).order_by("-verified")[:LIMIT]
        for row in rows:
            key = (row.scope, row.cue, row.action, row.successor)
            self.confirmed[key] = bytes(row.vector)
            self.streak[key] = row.consecutive_failures

    def classify_menu(self, identity, context, crops):
        """Predict a page independently of the eventual action and local OCR result."""
        if not identity or not 1 <= len(crops) <= 5:
            raise Unrecognized("選單未通過本地核對。")
        if any(c.ndim != 3 or c.shape[2] != 3 or not 8 <= len(c) <= 130 or
               not 12 <= c.shape[1] <= 540 or c.std() < 9 for c in crops):
            raise Unrecognized("選單標籤不清楚。")
        scope = scope_for(identity, context)
        vector = embedding(crops)
        # A quest can expire during battle. Still classify the return path from fresh evidence.
        expired = self.quest and context == self.quest.key and self.quest.expired()
        matches = {key[1] for key, saved in self.confirmed.items()
                   if not expired and key[0] == scope and key[1] in PAGES and similar(vector, saved)}
        if len(matches) > 1:
            raise Unrecognized("已有記憶指向不同選單，沒有送出操作。")
        if matches:
            self.counts["memory"] = self.counts.get("memory", 0) + 1
            return matches.pop(), vector
        # Session memoization is classification-only. It grants no action or durable memory.
        for prior, result in self.session.get(scope, []):
            if not expired and similar(vector, prior):
                return result, vector
        if self.calls >= MAX_REQUESTS:
            raise Unrecognized("本次選單判讀已達上限，沒有再呼叫模型。")
        self.calls += 1
        self.counts["vision"] = self.calls
        result = classify(crops)
        if not expired:
            self.session.setdefault(scope, []).append((vector, result))
        return result, vector

    def inspect(self, identity, context, cue, action, expected, crops):
        result, vector = self.classify_menu(identity, context, crops)
        if result != cue or cue == "unknown" or cue not in PAGES:
            raise Unrecognized("模型與本地選單核對結果不一致，沒有送出操作。")
        expiry = self.quest.until if self.quest and context == self.quest.key else None
        return Evidence(scope_for(identity, context), cue, action, tuple(expected), vector, expiry)

    def acknowledge(self, evidence):
        self.pending = (evidence, monotonic()) if evidence and evidence.expected else None

    def observe(self, cue):
        """Called only after a distinct, stable re-observation after acknowledged input."""
        if not self.pending:
            return
        evidence, sent = self.pending
        self.pending = None
        if monotonic() - sent > 60 or (evidence.expires_at and evidence.expires_at <= timezone.now()):
            return
        if cue not in evidence.expected:
            # Only a different, stable, known destination contradicts a learned step.
            if cue in (evidence.cue, "unknown") or (cue not in PAGES and cue != "hand"):
                return
            for expected in evidence.expected:
                key = (evidence.scope, evidence.cue, evidence.action, expected)
                if similar(evidence.vector, self.confirmed.get(key, b"")):
                    self._miss(key)
            return
        key = (evidence.scope, evidence.cue, evidence.action, cue)
        self._record(key, evidence.vector, evidence.expires_at)

    def record(self, cue, action, successor):
        """An acknowledged V08 menu action reached a verified game page."""
        self._record(("vmos-menu", cue, action, successor), b"", None)

    def miss(self, cue, action):
        """A verified contradiction of a V08 step, never an unknown or timeout."""
        for key in list(self.confirmed):
            if key[:3] == ("vmos-menu", cue, action):
                self._miss(key)

    def _miss(self, key):
        self.changes.setdefault(key, _Update()).failures += 1
        self.streak[key] += 1
        if self.streak[key] >= 2:
            del self.confirmed[key]
            self.session.pop(key[0], None)

    def _record(self, key, vector, expires_at):
        change = self.changes.setdefault(key, _Update())
        change.successes += 1
        change.vector, change.expires_at = vector, expires_at
        self.confirmed[key] = vector
        self.streak[key] = 0
        self.counts["verified"] = self.counts.get("verified", 0) + 1

    def flush(self):
        from .game_memory import ready

        if not self.changes or not ready():
            return
        with transaction.atomic():
            tenant = Tenant.objects.select_for_update().get(pk=self.tenant.pk)
            for key, change in self.changes.items():
                scope, cue, action, nxt = key
                lookup = dict(scope=scope, cue=cue, action=action, successor=nxt)
                failures = F("failure_count") + change.failures
                if change.successes:
                    data = dict(vector=change.vector, expires_at=change.expires_at, game_version=self.version,
                                consecutive_failures=self.streak[key])
                    tenant.transitions.update_or_create(
                        **lookup,
                        defaults=dict(data, success_count=F("success_count") + change.successes,
                                      failure_count=failures),
                        create_defaults=dict(data, success_count=change.successes, failure_count=change.failures),
                    )
                else:
                    # update() leaves auto_now untouched on failed observations.
                    tenant.transitions.filter(**lookup, game_version=self.version).update(
                        failure_count=failures, consecutive_failures=self.streak[key])
            old = list(tenant.transitions.order_by("-verified").values_list("pk", flat=True)[LIMIT:])
            if old:
                tenant.transitions.filter(pk__in=old).delete()
        self.changes.clear()
