"""Bounded, per-character visual memory for the Cloud Run worker.

Only confirmed transitions survive a session. The feature extraction, lookup and
candidate checks are offline. On a miss, the shared vision agent may classify the label strips.
"""
from dataclasses import dataclass
from hashlib import sha256
import os
from time import monotonic

import cv2 as cv
import numpy as np
from django.db import transaction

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


class Memory:
    def __init__(self, tenant, counts):
        self.tenant_id = tenant.pk
        self.counts = counts
        self.calls = 0
        self.confirmed = {
            (s, p, a, n): bytes(v) for s, p, a, n, v in
            tenant.transitions.order_by("-verified").values_list(
                "scope", "cue", "action", "successor", "vector")[:LIMIT]
        }
        self.pending = None
        self.changes = {}
        self.session = {}

    def classify_menu(self, identity, context, crops):
        """Predict a page independently of the eventual action and local OCR result."""
        if not identity or not 1 <= len(crops) <= 5:
            raise Unrecognized("選單未通過本地核對。")
        if any(c.ndim != 3 or c.shape[2] != 3 or not 8 <= len(c) <= 130 or
               not 12 <= c.shape[1] <= 540 or c.std() < 9 for c in crops):
            raise Unrecognized("選單標籤不清楚。")
        scope = scope_for(identity, context)
        vector = embedding(crops)
        matches = {key[1] for key, saved in self.confirmed.items()
                   if key[0] == scope and key[1] in PAGES and similar(vector, saved)}
        if len(matches) > 1:
            raise Unrecognized("已有記憶指向不同選單，沒有送出操作。")
        if matches:
            self.counts["memory"] = self.counts.get("memory", 0) + 1
            return matches.pop(), vector
        # Session memoization is classification-only. It grants no action or durable memory.
        for prior, result in self.session.get(scope, []):
            if similar(vector, prior):
                return result, vector
        if self.calls >= MAX_REQUESTS:
            raise Unrecognized("本次選單判讀已達上限，沒有再呼叫模型。")
        self.calls += 1
        self.counts["vision"] = self.calls
        result = classify(crops)
        self.session.setdefault(scope, []).append((vector, result))
        return result, vector

    def inspect(self, identity, context, cue, action, expected, crops):
        result, vector = self.classify_menu(identity, context, crops)
        if result != cue or cue == "unknown" or cue not in PAGES:
            raise Unrecognized("模型與本地選單核對結果不一致，沒有送出操作。")
        return Evidence(scope_for(identity, context), cue, action, tuple(expected), vector)

    def acknowledge(self, evidence):
        self.pending = (evidence, monotonic()) if evidence and evidence.expected else None

    def observe(self, cue):
        """Called only after a distinct, stable re-observation after acknowledged input."""
        if not self.pending:
            return
        evidence, sent = self.pending
        self.pending = None
        if cue not in evidence.expected or monotonic() - sent > 60:
            return
        key = (evidence.scope, evidence.cue, evidence.action, cue)
        self.changes[key] = self.confirmed[key] = evidence.vector
        self.counts["verified"] = self.counts.get("verified", 0) + 1

    def flush(self):
        if not self.changes:
            return
        with transaction.atomic():
            tenant = Tenant.objects.select_for_update().get(pk=self.tenant_id)
            for (scope, cue, action, nxt), vector in self.changes.items():
                tenant.transitions.update_or_create(
                    scope=scope, cue=cue, action=action, successor=nxt, defaults={"vector": vector}
                )
            old = list(tenant.transitions.order_by("-verified").values_list("pk", flat=True)[LIMIT:])
            if old:
                tenant.transitions.filter(pk__in=old).delete()
        self.changes.clear()
