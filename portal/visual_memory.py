"""Task-scoped visual memory for the Cloud Run worker.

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
from .models import Knowledge, Tenant, VisualTransition
from .targets import binding, common_taps, demonstrated_variation, digest, match_target
from .vmos_observer import _ACTIONS

# Four 256-byte HOG bands. New gesture rows append 0, 2 or 4 unsigned coordinates.
_SCREEN = 4 * 256
_CATALOGUE = ("events:catalogue:", "events:public:")
_STAGE_INDEPENDENT = {"events", "login", "results", "home"}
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
_MENU_ACTIONS = _ACTIONS | GESTURES.keys() | {"wait", "notice", "download", "back", "category", "entrance", "event_list", "results", "teammates"}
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


def similar(left, right, *, whole=False):
    if not left or len(left) != len(right) or len(left) % 256:
        return False
    a, b = [np.frombuffer(v, np.uint8).astype(np.float32).reshape(-1, len(left) if whole else 256) for v in (left, right)]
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
    def __init__(self, tenant, counts, quest=None, *, goals=()):
        from .game_memory import game_version

        self.tenant = tenant
        self.signature = tenant.signature
        self.quest = quest
        self.counts = counts
        self.goals = goals
        self.calls = 0
        self.version = None
        self.set_version(game_version(tenant))

    def set_version(self, version):
        """Bind to the actual installation before the first observation."""
        if version == self.version:
            return
        self.version = version
        self.edges = {}
        self.by_subject = {}
        self.last_miss = ""
        self.last_adaptive = None
        self.cache = {}
        self.general = set()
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
        self.refresh()

    def checkpoint(self, job_id, execution, stop):
        """Publish this round only while the same worker still owns the assignment."""
        from .game_memory import game_version
        from .models import Job
        from .vmos_access import authorized

        if not execution or stop.is_set():
            return False
        with transaction.atomic():
            tenant = Tenant.objects.select_for_update().filter(pk=self.tenant.pk, enabled=True).first()
            if (not tenant or tenant.removing or tenant.revision != self.tenant.revision
                    or game_version(tenant) != self.version):
                return False
            job = (Job.objects.select_for_update(of=("self",)).select_related("actor")
                   .filter(pk=job_id, tenant=tenant, action="run", active=True, result="running",
                           execution=execution, stop="").first())
            if not job or not authorized(job, tenant) or stop.is_set():
                return False
            self.flush()
        if self.game and self.version:
            self.refresh()
        return not stop.is_set()

    def refresh(self):
        """Read active IDs and revisions. Fetch only new or changed payloads, drop retired rows."""
        rows = VisualTransition.active(self.tenant, version=self.version)
        if self.game:
            rows = rows | VisualTransition.active(None, version=self.version, shared=True)
        if self.goals:
            scopes = {s for goal in self.goals for s in self._scopes(goal)}
            rows = rows.filter(Q(scope__in=scopes) | Q(scope__startswith="g:", knowledge__example__gt=""))
        examples, candidates, relevant = {}, {}, {}
        # Only read labels outside the requested scopes. A general relation needs
        # different events, even when their views are identical.
        for pk, stamp, failures, scope, source, relation, target, dest, example, bound, cue in rows.values_list(
                "pk", "verified", "failure_count", "scope", "knowledge__subject", "knowledge__relation",
                "knowledge__target", "knowledge__object", "knowledge__example", "knowledge__bound", "cue"):
            direct = not self.goals or scope in scopes
            if direct:
                relevant[pk] = (stamp, failures)
            if example and scope.startswith("g:") and source and relation and target and dest:
                edge = (source, relation, target, dest)
                examples.setdefault(edge, set()).add(example)
                if not direct and self.quest and bound and bound == binding(target, self.quest):
                    by_event = candidates.setdefault(edge, {})
                    by_event[example] = max((stamp, pk, failures, cue), by_event.get(example, ()))
        self.general = {edge for edge, events in examples.items() if len(events) >= 2}
        for edge in self.general & candidates.keys():
            # Prefer a different screen/tap cue for the second slot. Fall back
            # to the next event when all cues coincide (a cue is not a crop).
            ranked = sorted(candidates[edge].values(), reverse=True)
            if len(ranked) > 2 and ranked[0][3] == ranked[1][3]:
                ranked[1] = next((row for row in ranked[2:] if row[3] != ranked[0][3]), ranked[1])
            for stamp, pk, failures, _ in ranked[:2]:
                relevant[pk] = (stamp, failures)
        cache = {pk: row for pk, row in self.cache.items()
                 if relevant.get(pk) == (row.verified, row.failure_count)}
        for row in rows.filter(pk__in=relevant.keys() - cache.keys()).select_related("knowledge"):
            cache[row.pk] = row
        self.cache = cache
        self.confirmed.clear()
        self.history.clear()
        self.points.clear()
        self.edges.clear()
        self.by_subject.clear()
        self.borrowed.clear()
        self.outcomes.clear()
        for row in sorted(cache.values(), key=lambda r: (r.tenant_id == self.tenant.pk, r.verified), reverse=True):
            shared = row.tenant_id != self.tenant.pk
            key = (row.scope, row.cue, row.action, row.successor)
            if key in self.confirmed:
                continue
            if shared:
                self.borrowed[key] = row.pk
            if edge := getattr(row, "knowledge", None):
                info = {k: getattr(edge, k) for k in ("subject", "relation", "object", "target", "bound",
                                                       "example", "offset", "duration_ms")}
                info["template"] = bytes(edge.template)
                info["variation"] = bytes(edge.variation or b"")
                self._store_edge(key, info)
            data = bytes(row.vector)
            if len(data) in (_SCREEN + 4, _SCREEN + 8):
                self.points[key] = struct.unpack(">2H" if len(data) == _SCREEN + 4 else ">4H", data[_SCREEN:])
                data = data[:_SCREEN]
            self.confirmed[key] = data
            self.history[key] = _History(row.success_count, row.failure_count, row.consecutive_failures,
                                         row.verified, row.expires_at)

    def _scopes(self, goal):
        stage = stage_key(self.quest) if self.quest and goal.partition(":")[0] not in _STAGE_INDEPENDENT else ""
        context = f"menu-v1\0{self.version}\0{stage}\0{goal}\0".encode()
        private = sha256(context + bytes(self.signature or b"")).hexdigest()
        scope = private
        if self.game and (goal.startswith("events:public:") or goal.partition(":")[0] in _SHARED_PHASES):
            scope = "g:" + sha256(context).hexdigest()[:62]
        return scope, private

    def _context(self, goal, image, *, page=False):
        scope, private = self._scopes(goal)
        vector = image if isinstance(image, bytes) else menu_vector(image)
        now = timezone.now()
        keys = []
        for key, saved in self.confirmed.items():
            if key[0] not in (scope, private):
                continue
            # The catalogue scope already binds the content, excluding the changing player HUD.
            if not goal.startswith(_CATALOGUE) and vector != saved and not similar(vector, saved, whole=page):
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

    def wait_for(self, goal, vector):
        if not self.version or not hints_enabled():
            return None
        _, _, keys = self._context(goal, vector)
        waits = [k for k in keys if k[2] == "wait" and self.outcomes.get(k) is not False
                 and self.edges.get(k, {}).get("duration_ms")]
        if not waits or any(k[2] in GESTURES for k in keys):
            return None
        key = max(waits, key=lambda k: (self.history[k].rank(), self.history[k].verified))
        return key, self.edges[key]["duration_ms"]

    def wait_started(self):
        self.count("local_waits")

    def wait_miss(self, key):
        if key in self.confirmed:
            self._contradict(key)

    def wait_result(self, goal, vector, elapsed_ms, cue, after, replay):
        if replay is not None:
            self.count("wait_success")
        if not vector:
            # Motion is an observed state, independent of the particular animation.
            # A new hand and a settled view are distinct outcomes of the same pause.
            if self.version:
                scope, _ = self._scopes(goal)
                dest = {"battle": "hand", "results": "stable", "menu": "menu"}[cue]
                key = (scope, "battle_motion", "wait", dest)
                n = self.history[key].successes if key in self.edges else 0
                duration = self.edges[key]["duration_ms"] if n else 0
                self.edges[key] = dict(subject="battle", relation="wait", object=dest, target="",
                                       duration_ms=max(1, round((duration * n + elapsed_ms) / (n + 1))))
                self.outcomes[key] = True
                self._record(key, b"", None)
            return
        self.learn(goal, vector, "wait", cue, after=after, replay=replay,
                   edge=dict(subject="", relation="wait", object=cue, target="", duration_ms=max(1, elapsed_ms)))

    def _eligible(self, goal, key, edge):
        if key[0] in self._scopes(goal):
            return True
        if not (goal.startswith("event_run:") and key[0].startswith("g:") and self.quest):
            return False
        triple = (edge["subject"], edge["relation"], edge["target"], edge["object"])
        return (triple in self.general and bool(edge["bound"])
                and edge["bound"] == binding(edge["target"], self.quest))

    def _store_edge(self, key, edge):
        old = self.edges.get(key, {}).get("subject")
        if old in self.by_subject:
            self.by_subject[old].discard(key)
        self.edges[key] = edge
        if edge.get("subject"):
            self.by_subject.setdefault(edge["subject"], set()).add(key)

    def _next_steps(self, goal, previous, now):
        """Follow the last demonstrated transition, including a fresh model action."""
        if not previous:
            return set(), 0
        durations = []
        subjects = {previous["object"]} if previous.get("object") else set()
        if not subjects and previous.get("relation") and previous.get("target"):
            for key in self.by_subject.get(previous.get("subject"), ()):
                edge = self.edges[key]
                if (edge.get("object") and edge["relation"] == previous["relation"]
                        and edge["target"] == previous["target"] and self._active_edge(goal, key, now)):
                    subjects.add(edge["object"])
                    if edge.get("duration_ms"):
                        durations.append(edge["duration_ms"])
        keys = {key for subject in subjects for key in self.by_subject.get(subject, ())}
        return keys, min(durations, default=0)

    def _active_edge(self, goal, key, now):
        if key not in self.confirmed or self.outcomes.get(key) is False:
            return False
        history = self.history[key]
        return (history.verified > now - VisualTransition.FRESH_FOR
                and (not history.expires_at or history.expires_at > now)
                and self._eligible(goal, key, self.edges[key]))

    def context_hint(self, goal):
        if not hints_enabled():
            return ""
        hints = sorted(self.general) if goal.startswith("event_run:") else []
        for key, edge in self.edges.items():
            if (key[0] in self._scopes(goal) and key in self.confirmed and self.outcomes.get(key) is not False
                    and edge["subject"] and edge["relation"] and edge["object"]):
                hints.append((edge["subject"], edge["relation"], edge["target"], edge["object"]))
        return " | ".join(dict.fromkeys(f"{s} -> {r} {t} -> {d}" for s, r, t, d in hints))[:600]

    def predict(self, goal, previous):
        """Resolve the last action once. Only live targets can wake a moving screen."""
        if not previous or not self.version or not hints_enabled() or goal.startswith("events"):
            return None
        now = timezone.now()
        candidates, duration_ms = self._next_steps(goal, previous, now)
        keys = frozenset(k for k in candidates
                         if self.edges[k].get("template") and self._active_edge(goal, k, now))
        return (goal, self._route(goal, keys, now) or keys, duration_ms) if keys else None

    def match_prediction(self, prepared, screen):
        """Probe only the expected successors, without HOG, full lookup or logging misses."""
        if not prepared or not hints_enabled():
            return None
        goal, keys, _ = prepared
        step, _ = self._match_targets(goal, screen, (keys,), timezone.now())
        return step

    def _route(self, goal, candidates, now):
        """Walk verified transitions backwards from battle, inside this task's scopes."""
        if not goal.startswith(("event_run:", "loadout:")) or not candidates:
            return set()
        # Shared navigation can end at this player's private loadout. Join via
        # observed frames in memory only, never publish the player's choice.
        goals = {goal}
        if goal in self.goals:
            goals.update(g for g in self.goals if g.startswith(("event_run:", "loadout:")))
        incoming = {}
        for key, edge in self.edges.items():
            if (key[2] != "tap" or not edge.get("template")
                    or not any(self._active_edge(g, key, now) for g in goals)):
                continue
            dest = edge.get("object")
            if dest and (dest != "battle" or key[3] == "battle"):
                incoming.setdefault(dest, set()).add(key)
            if key[3].startswith("#"):
                incoming.setdefault(key[3], set()).add(key)

        frontier, seen = {"battle"}, set()
        while frontier:
            steps = {k for state in frontier for k in incoming.get(state, ())}
            # Only choose between actions available at the recognized source.
            choices = steps & candidates
            if choices:
                return choices
            seen.update(frontier)
            frontier = {self.edges[k].get("subject") for k in steps}
            frontier.update("#" + sha256(self.confirmed[k]).hexdigest()[:23] for k in steps)
            frontier = frontier - seen - {"", None}
        return set()

    def consistent_target(self, goal, key, gray, point, *, locations=None):
        """Reject different live positions for the same verified, bound control."""
        edge = self.edges[key]
        if not edge.get("bound") or not goal.startswith("event_run:"):
            return True
        now = timezone.now()
        matches = [(edge, point)]
        for other in self.by_subject.get(edge["subject"], ()):
            alt = self.edges[other]
            if (other == key or not alt.get("template")
                    or any(alt.get(k) != edge.get(k) for k in ("relation", "target", "object", "bound"))
                    or not self._active_edge(goal, other, now)):
                continue
            label = (alt["template"], tuple(alt["offset"]), alt.get("variation"), alt.get("target"))
            hit = locations.get(label) if locations is not None else None
            pos, reason = hit or match_target(gray, alt)
            if reason == "ambiguous":
                return False
            if pos:
                matches.append((alt, pos))
        return len(matches) == 1 or point in common_taps(matches)

    def _match_targets(self, goal, screen, groups, now, *, context=()):
        gray = None
        locations = {}
        miss = ""
        scopes = self._scopes(goal)
        for candidates in groups:
            matches = {}
            for key in candidates:
                edge = self.edges.get(key)
                if not edge or not edge.get("template") or not self._active_edge(goal, key, now):
                    continue
                if gray is None:
                    gray = cv.cvtColor(screen, cv.COLOR_BGR2GRAY)
                label = (edge["template"], tuple(edge["offset"]), edge.get("variation"), edge.get("target"))
                if label not in locations:
                    locations[label] = match_target(gray, edge)
                point, reason = locations[label]
                if point:
                    matches[key] = point, reason
                elif miss != "ambiguous":
                    miss = reason
            if not matches:
                continue
            local = {k: p for k, p in matches.items() if k[0] in scopes}
            # A persistent control can match on several pages. Prefer live labels
            # demonstrated on this page, retaining relocation when none qualify.
            contextual = {k: p for k, p in matches.items() if k in context}
            matches = contextual or local or matches
            if len(matches) > 1:
                shared = common_taps([(self.edges[k], m[0]) for k, m in matches.items()])
                matches = {k: m for k, m in matches.items() if m[0] in shared}
                if not matches:
                    return None, "ambiguous"
            best = max(matches, key=lambda k: (self.history[k].rank(), self.history[k].verified))
            point, reason = matches[best]
            if not self.consistent_target(goal, best, gray, point, locations=locations):
                return None, "ambiguous"
            self.last_adaptive = best if reason == "adaptive" else None
            return (best[2], best[3], None, point, best), ""
        return None, miss

    def recommend(self, goal, image, landmarks=(), *, screen=None, previous=None, prepared=None):
        """Prefer a live landmark and fall back to the verified screen-relative gesture."""
        self.last_miss = ""
        self.last_adaptive = None
        if not self.version or not self.confirmed or not hints_enabled():
            return self._miss_reason("no_memory")
        # Use the whole menu for page recognition. The live control is
        # localized separately; a page match alone never authorizes a tap.
        navigation = screen is not None and goal.startswith(("loadout:", "event_run:"))
        _, vector, keys = self._context(goal, image, page=navigation)
        if goal in ("events", "events:public", "events:catalogue"):
            # Legacy exploration records lack a content fingerprint.
            return self._miss_reason("no_memory")
        if goal.startswith(_CATALOGUE):
            from .scan_cache import fingerprint

            if screen is None or fingerprint(screen) != goal.split(":")[2]:
                return self._miss_reason("visual_mismatch")
            # The scope includes the previously read content and visit number.
            # A contradictory demonstration leaves the choice to the model.
            keys = [k for k in keys if k[2] in GESTURES and self.outcomes.get(k) is not False
                    and len(self.points.get(k, ())) == len(GESTURES[k[2]])]
            if len({(k[2], self.points.get(k, ())) for k in keys}) != 1:
                return self._miss_reason("ambiguous" if keys else "no_memory")
            best = max(keys, key=lambda k: self.history[k].rank())
            edge = self.edges.get(best, {})
            points = self.points.get(best, ())
            if edge.get("template"):
                points, miss = match_target(cv.cvtColor(screen, cv.COLOR_BGR2GRAY), edge)
                if not points:
                    return self._miss_reason(miss)
            return best[2], best[3], None, points, best
        now = timezone.now()
        preferred = prepared[1] if prepared else self._next_steps(goal, previous, now)[0]
        context = set(keys)
        grounded = any(self.edges.get(k, {}).get("template") for k in context)
        keys = [k for k in keys if k[2] != "wait" and not self.edges.get(k, {}).get("template")
                and (self.outcomes.get(k) is not False or k[2] not in GESTURES)]
        # Only exact views may reuse an ungrounded coordinate in a dynamic dungeon menu.
        if screen is not None:
            keys = [k for k in keys if k[2] != "tap" or (not grounded and vector == self.confirmed[k])]
        miss = ""
        if screen is not None:
            source = (preferred & context) or context or preferred
            route = self._route(goal, source, now)
            # If the shortest path is unavailable, try only this page's alternatives.
            if route and context:
                groups = (route, context - route)
            else:
                groups = (route, preferred - route, (k for k in self.edges if k not in preferred and k not in route))
            step, miss = self._match_targets(goal, screen, groups, now, context=context)
            if step:
                return step
            if miss == "ambiguous" or route and context:
                return self._miss_reason(miss or "target_missing")
        if not keys:
            if not miss:
                scopes = self._scopes(goal)
                known = any(k[0] in scopes and k[2] != "wait" for k in self.confirmed)
                miss = "visual_mismatch" if known else "no_memory"
            return self._miss_reason(miss)
        best = max(keys, key=lambda key: (key in preferred, self.history[key].rank(), key[1] in landmarks,
                                         key not in self.borrowed, self.history[key].verified))
        result = (best[2], best[3], best[1] if best[1].startswith("@") else None)
        return (*result, self.points.get(best, ()), best)

    def count(self, name):
        self.counts[name] = self.counts.get(name, 0) + 1

    def nav_miss(self, reason):
        self.count("nav_miss_" + reason)

    def _miss_reason(self, reason):
        self.last_miss = reason
        return None

    def hint_for(self, goal, image, last_action=None):
        return self.hint(self.recommend(goal, image), last_action)

    def hint(self, step, last_action):
        if not step:
            return self.game.hint(last_action) if self.game and last_action else ""
        self.count("memory")
        self.counts.setdefault("replayed", 0)
        self.counts.setdefault("replay_success", 0)
        if self.last_adaptive is not None and step[-1] == self.last_adaptive:
            self.count("adaptive_hits")
        target = "next screen" if step[1].startswith("#") else step[1]
        return f"Similar verified menu: {step[0]} -> {target}."

    def replayed(self, *, verified=False, navigation=False):
        if navigation:
            self.count("nav_replays")
        self.count("replay_success" if verified else "replayed")

    def learn(self, goal, image, action, successor, *, expires_at=None, landmark=None, points=(), after=None, edge=None, replay=None):
        """The phone acknowledged the input and a fresh observation confirmed its destination."""
        if not self.version or action not in _MENU_ACTIONS or successor not in _DESTINATIONS:
            return
        # A global results screen has no task parameters to bind to a future run.
        if edge and goal.startswith("results:") and edge.get("target", "").startswith("$"):
            return
        if expires_at is None and self.quest and goal.partition(":")[0] not in _STAGE_INDEPENDENT:
            expires_at = self.quest.until
        if expires_at and expires_at <= timezone.now():
            return
        if replay in self.confirmed and replay in self.edges:
            # A relocated replay confirms the original evidence. It cannot create
            # a second independent demonstration of the same semantic relation.
            if self.outcomes.get(replay) is None:
                old = self.edges[replay]
                if edge and edge.get("variation"):
                    old["variation"] = edge["variation"]
                if edge and edge.get("object") and not old.get("object"):
                    old["object"] = edge["object"]
                if edge and edge.get("duration_ms"):
                    n = self.history[replay].successes
                    old["duration_ms"] = round((n * old["duration_ms"] + edge["duration_ms"]) / (n + 1))
                self.outcomes[replay] = True
                self._record(replay, self.confirmed[replay], self.history[replay].expires_at)
            return replay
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
            if edge:
                if goal.startswith("event_run:") and self.quest and action == "tap":
                    edge.update(example=digest(self.quest.jp), bound=binding(edge["target"], self.quest))
                if action == "tap" and edge.get("template") and edge.get("target") and not goal.startswith("events:"):
                    # New model demonstrations can teach a target even when its replay missed.
                    now = timezone.now()
                    previous = self.by_subject.get(edge.get("subject"), ())
                    for prior in sorted(previous, key=lambda k: self.history[k].verified, reverse=True):
                        old = self.edges[prior]
                        if (prior[0] == scope and old.get("template") and old["target"] == edge["target"]
                                and self._active_edge(goal, prior, now)):
                            delta = demonstrated_variation(edge, old)
                            if delta:
                                edge["variation"] = delta
                                break
                self._store_edge(key, edge)
            for prior in keys:
                if action != "wait" and not points and prior[2] == action and self._result(prior) != self._result(key):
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
            self.count("memory")
            return matches.pop(), vector
        # Session memoization is classification-only. It grants no action or durable memory.
        for prior, result in self.session.get(scope, []):
            if not expired and similar(vector, prior):
                return result, vector
        if self.calls >= MAX_REQUESTS:
            raise Unrecognized("本次選單判讀已達上限，沒有再呼叫模型。")
        self.calls += 1
        self.count("vision")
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
        self.count("verified")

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
                    row, _ = tenant.transitions.update_or_create(
                        **lookup,
                        defaults=defaults,
                        create_defaults=dict(data, success_count=change.successes, failure_count=change.failures),
                    )
                    if change.successes and key in self.edges:
                        Knowledge.objects.update_or_create(transition=row, defaults=self.edges[key])
                else:
                    # update() leaves auto_now untouched on failed observations.
                    rows = tenant.transitions
                    if key in self.borrowed:
                        rows = VisualTransition.objects.filter(pk=self.borrowed[key], scope__startswith="g:")
                    rows.filter(**lookup, game_version=self.version).update(
                        failure_count=failures, consecutive_failures=F("consecutive_failures") + change.failures)
        self.changes.clear()
