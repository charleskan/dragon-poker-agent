"""Bounded, per-character visual memory for the Cloud Run worker.

Only confirmed transitions survive a session. The feature extraction, lookup and
candidate checks are offline. On a miss, the shared vision agent may classify the label strips.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import os
from time import monotonic
import struct

import cv2 as cv
import numpy as np
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from drapo.registration import Unrecognized
from drapo.vision_agent import GESTURES
from .game_memory import hints_enabled, stage_key
from .models import Tenant, VisualTransition
from .vmos_observer import _ACTIONS

LIMIT = 128
# Four 256-byte HOG bands. New gesture rows append 0, 2 or 4 unsigned coordinates.
_SCREEN = 4 * 256
_STAGE_INDEPENDENT = {"login", "results", "home"}
_SHARED_PHASES = {"results", "event_run", "home", "menu", "return_home", "event_list", "collab", "difficulty"}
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
_MENU_ACTIONS = _ACTIONS | GESTURES.keys() | {"notice", "download", "back", "category", "entrance", "event_list", "results", "teammates"}
_DESTINATIONS = frozenset(("battle", "depart", "home", "event_list", "collab", "difficulty", "cards", "deck", "sp", "everyone",
                           "areas", "stage", "menu", "category", "notice", "download", "results", "teammates"))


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


def menu_vector(image):
    """Represent each band independently, omitting the changing HUD."""
    return embedding(np.split(image[96:1176], 4))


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


@dataclass
class _History:
    successes: int = 0
    failures: int = 0
    streak: int = 0
    verified: datetime | None = None
    expires_at: datetime | None = None

    def rank(self):
        # A single success should not outrank a long, consistently verified route.
        return (self.successes + 1) / (self.successes + self.failures + 2)


def purge_expired(now=None):
    now = now or timezone.now()
    return VisualTransition.objects.filter(
        Q(verified__lte=now - timedelta(days=90)) | Q(expires_at__lte=now)
        | Q(consecutive_failures__gte=VisualTransition.MAX_FAILURES)
    ).delete()[0]


class Memory:
    def __init__(self, tenant, counts, quest=None):
        from .game_memory import game_version

        self.tenant = tenant
        self.signature = tenant.signature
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
        self.history = {}
        self.points = {}
        self.borrowed = {}
        self.outcomes = {}
        self.pending = None
        self.changes = {}
        self.session = {}
        self.game = None
        from .game_memory import GameMemory, ready

        if not ready():
            return
        if self.tenant.provider == "vmos":
            self.game = GameMemory(self)
            if not version:
                return
        personal = VisualTransition.active(self.tenant, version=version)
        self._load(personal)
        if self.game:
            shared = VisualTransition.active(None, version=version, shared=True)
            self._load(shared.exclude(tenant=self.tenant), shared=True)

    def _load(self, rows, shared=False):
        for row in rows.order_by("-verified")[:LIMIT]:
            key = (row.scope, row.cue, row.action, row.successor)
            if key in self.confirmed:
                continue
            if shared:
                self.borrowed[key] = row.pk
            data = bytes(row.vector)
            if len(data) in (_SCREEN + 4, _SCREEN + 8):
                self.points[key] = struct.unpack(">2H" if len(data) == _SCREEN + 4 else ">4H", data[_SCREEN:])
                data = data[:_SCREEN]
            self.confirmed[key] = data
            self.history[key] = _History(row.success_count, row.failure_count, row.consecutive_failures,
                                         row.verified, row.expires_at)

    def _context(self, goal, image):
        stage = stage_key(self.quest) if self.quest and goal.partition(":")[0] not in _STAGE_INDEPENDENT else ""
        context = f"menu-v1\0{self.version}\0{stage}\0{goal}\0".encode()
        private = sha256(context + bytes(self.signature or b"")).hexdigest()
        scope = private
        if self.game and goal.partition(":")[0] in _SHARED_PHASES:
            scope = "g:" + sha256(context).hexdigest()[:62]
        vector = image if isinstance(image, bytes) else menu_vector(image)
        now = timezone.now()
        keys = []
        for key, saved in self.confirmed.items():
            if key[0] not in (scope, private):
                continue
            if vector != saved and not similar(vector, saved):
                continue
            entry = self.history[key]
            if entry.verified > now - VisualTransition.FRESH_FOR and (not entry.expires_at or entry.expires_at > now):
                keys.append(key)
        return scope, vector, keys

    def _result(self, key):
        # Intermediate frames vary even when the same gesture reached the verified goal.
        if key[3].startswith("#"):
            return key[2], self.points.get(key, ())
        return key[3]

    def recommend(self, goal, image, landmarks=()):
        """Prefer a live landmark and fall back to the verified screen-relative gesture."""
        if not self.version or not self.confirmed or not hints_enabled():
            return None
        _, _, keys = self._context(goal, image)
        keys = [k for k in keys if self.outcomes.get(k) is not False or k[2] not in GESTURES]
        if not keys:
            return None
        best = max(keys, key=lambda key: (self.history[key].rank(), key[1] in landmarks,
                                         key not in self.borrowed, self.history[key].verified))
        result = (best[2], best[3], best[1] if best[1].startswith("@") else None)
        return (*result, self.points.get(best, ()), best)

    def hint_for(self, goal, image, last_action=None):
        return self.hint(self.recommend(goal, image), last_action)

    def hint(self, step, last_action):
        if not step:
            return self.game.hint(last_action) if self.game and last_action else ""
        self.counts["memory"] = self.counts.get("memory", 0) + 1
        self.counts.setdefault("replayed", 0)
        self.counts.setdefault("replay_success", 0)
        target = "next screen" if step[1].startswith("#") else step[1]
        return f"Similar verified menu: {step[0]} -> {target}."

    def replayed(self, *, verified=False):
        name = "replay_success" if verified else "replayed"
        self.counts[name] = self.counts.get(name, 0) + 1

    def learn(self, goal, image, action, successor, *, expires_at=None, landmark=None, points=(), after=None):
        """The phone acknowledged the input and a fresh observation confirmed its destination."""
        if not self.version or action not in _MENU_ACTIONS or successor not in _DESTINATIONS:
            return
        if expires_at is None and self.quest and goal.partition(":")[0] not in _STAGE_INDEPENDENT:
            expires_at = self.quest.until
        if expires_at and expires_at <= timezone.now():
            return
        scope, vector, keys = self._context(goal, image)
        if not any(vector):
            return
        if after is not None:
            successor = "#" + sha256(after).hexdigest()[:23]
        cue = landmark or sha256(vector + str(points).encode()).hexdigest()[:24]
        key = (scope, cue, action, successor)
        # Re-observing the same result on consecutive frames adds no evidence.
        if not self.outcomes.get(key):
            self.points[key] = points
            for prior in keys:
                if not points and prior[2] == action and self._result(prior) != self._result(key):
                    self._contradict(prior)
            self.outcomes[key] = True
            self._record(key, vector, expires_at)
        return key

    def failed_step(self, step, outcome):
        """A stalled input or a loop is evidence against this particular gesture."""
        if step.replay is not None:
            if step.replay in self.confirmed:
                self._contradict(step.replay)
            return
        if not self.version or not any(step.vector):
            return
        scope, vector, _ = self._context(step.source, step.vector)
        cue = step.landmark or sha256(vector + str(step.points).encode()).hexdigest()[:24]
        key = (scope, cue, step.action, outcome)
        self.points[key] = step.points
        self.history[key] = _History(expires_at=step.expires_at)
        self.changes[key] = _Update(failures=1, vector=vector)

    def contradict(self, goal, image, action, successor):
        """A stable, different destination disproved the expected successor."""
        if self.version:
            _, _, keys = self._context(goal, image)
            for key in keys:
                if key[2:] == (action, successor):
                    self._contradict(key)

    def _contradict(self, key):
        if self.outcomes.get(key) is not False:
            self.outcomes[key] = False
            self._miss(key)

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
        self.counts["vision"] = self.counts.get("vision", 0) + 1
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
        # A named page may have several valid paths. Only matched screens can disprove one.
        self._record(("vmos-menu", cue, action, successor), b"", None)

    def miss(self, cue, action):
        """A verified contradiction of a V08 step, never an unknown or timeout."""
        for key in list(self.confirmed):
            if key[:3] == ("vmos-menu", cue, action):
                self._miss(key)

    def _miss(self, key):
        self.changes.setdefault(key, _Update()).failures += 1
        entry = self.history[key]
        entry.failures += 1
        entry.streak += 1
        if entry.streak >= VisualTransition.MAX_FAILURES:
            del self.confirmed[key]
            self.session.pop(key[0], None)

    def _record(self, key, vector, expires_at):
        change = self.changes.setdefault(key, _Update())
        change.successes += 1
        change.vector = vector
        entry = self.history.setdefault(key, _History())
        entry.successes += 1
        entry.verified, entry.expires_at = timezone.now(), expires_at
        entry.streak = 0
        self.confirmed[key] = vector
        self.counts["verified"] = self.counts.get("verified", 0) + 1

    def flush(self):
        from .game_memory import ready

        if not self.changes or (self.tenant.provider == "vmos" and not self.version) or not ready():
            return
        with transaction.atomic():
            tenant = Tenant.objects.select_for_update().get(pk=self.tenant.pk)
            for key, change in self.changes.items():
                scope, cue, action, nxt = key
                entry = self.history[key]
                lookup = dict(scope=scope, cue=cue, action=action, successor=nxt)
                failures = F("failure_count") + change.failures
                if change.successes or change.vector:
                    vector = change.vector + b"".join(struct.pack(">H", n) for n in self.points.get(key, ()))
                    data = dict(vector=vector, expires_at=entry.expires_at, game_version=self.version,
                                consecutive_failures=entry.streak if change.successes else change.failures)
                    defaults = dict(data, success_count=F("success_count") + change.successes, failure_count=failures)
                    if not change.successes:
                        defaults["consecutive_failures"] = F("consecutive_failures") + change.failures
                    tenant.transitions.update_or_create(
                        **lookup,
                        defaults=defaults,
                        create_defaults=dict(data, success_count=change.successes, failure_count=change.failures),
                    )
                else:
                    # update() leaves auto_now untouched on failed observations.
                    rows = tenant.transitions
                    if key in self.borrowed:
                        rows = VisualTransition.objects.filter(pk=self.borrowed[key], scope__startswith="g:")
                    rows.filter(**lookup, game_version=self.version).update(
                        failure_count=failures, consecutive_failures=F("consecutive_failures") + change.failures)
            old = list(tenant.transitions.order_by("-verified").values_list("pk", flat=True)[LIMIT:])
            if old:
                tenant.transitions.filter(pk__in=old).delete()
        self.changes.clear()
