"""VMOS diagnostics. Retain the latest frame and recent menu decisions until an incident."""
from collections import deque
from datetime import UTC, datetime, timedelta
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from drapo.provider_errors import details
from .models import Job, ScreenIncident, Tenant

IMAGE_TTL = timedelta(days=7)
MAX_IMAGES = 32
MAX_IMAGE_BYTES = 512 * 1024
MAX_DECISIONS = 50
REPLAY_KEYS = ("graph_predictions", "graph_hits", "adaptive_hits", "result_replays")
NAV_MISS_KEYS = (
    "nav_miss_no_memory", "nav_miss_visual_mismatch", "nav_miss_target_missing", "nav_miss_ambiguous",
    "nav_miss_stale_frame", "nav_miss_no_progress", "nav_miss_wait_expired",
)
PHASES = frozenset(("event_run", "loadout", "home", "everyone", "areas", "stage", "confirm", "battle", "results", "return",
                    "menu", "sync", "events", "event_list", "collab", "difficulty", "return_home",
                    "transfer", "login", "download", "unknown", "category", "cards", "deck", "sp"))
MODELS = frozenset(("google/gemini-4-neon", "typesafe/jev-1.16", "agent", "local"))
ACTIONS = frozenset(("record_event", "tap", "swipe", "screenshot", "finish", "victory", "wait", "resume", "notice", "download", "transfer", "stop", "unknown", "rescan",
                     "home", "cards", "deck", "sp", "scroll", "special", "event_list", "collab",
                     "difficulty", "category", "entrance", "back", "dungeon", "everyone", "area",
                     "stage", "depart", "confirm", "results", "teammates", "returned", "observe",
                     "done", "ack"))
OUTCOMES = frozenset(("proposed", "executed", "stopped", "waiting", "rejected", "failed",
                      "acknowledged", "verified", "learned"))
REASONS = frozenset(("", "risk", "protected", "timeout", "low_confidence", "unavailable", "invalid",
                     "tool_count", "tool_args", "tool_forbidden",
                     "stale", "duplicate", "cancelled", "no_action", "blocked", "unknown", "limit",
                     "menu_unverified", "menu_changed", "model_disagreement", "unconfirmed_input",
                     "incomplete_tiers", "no_recognized_action", "home_unverified", "stp_unverified",
                     "stp_unavailable", "cost_changed", "clear_unverified", "quest_closed", "defeat",
                     "session_conflict", "login_unavailable", "unknown_screen", "recovery_unverified",
                     "stream_error", "setup_error", "worker_error", "profile_unverified",
                     "ocr_unavailable", "keyboard", "keyboard_unavailable", "not_ready", "model_timeout",
                     "no_progress", "late", "missing_target",
                     "invalid_target", "low_probability", "low_validity", "low_box_confidence",
                     "ambiguous", "mismatch", "memory_hit", "memory_miss", "memory_conflict"))


def _enum(value, allowed, default):
    return value if type(value) is str and value in allowed else default


def normalize_phase(phase):
    return _enum(phase, PHASES, "unknown")


def sanitize_decision(record):
    """Allow only fixed labels and finite measurements on write and on display."""
    if type(record) is not dict:
        return {}
    confidence = record.get("confidence")
    elapsed = record.get("elapsed_ms")
    timestamp = record.get("timestamp")
    when = ""
    if type(timestamp) is str and len(timestamp) <= 35:
        try:
            moment = datetime.fromisoformat(timestamp)
            if moment.tzinfo:
                when = moment.astimezone(UTC).isoformat()
        except (ValueError, OverflowError):
            pass
    entry = dict(model=_enum(record.get("model"), MODELS, "agent"),
                 action=_enum(record.get("action"), ACTIONS, "unknown"),
                 outcome=_enum(record.get("outcome"), OUTCOMES, "failed"),
                 reason=_enum(record.get("reason", ""), REASONS, "invalid"),
                 confidence=round(confidence, 4) if type(confidence) in (float, int) and 0 <= confidence <= 1 else None,
                 elapsed_ms=elapsed if type(elapsed) is int and 0 <= elapsed <= 600_000 else 0,
                 timestamp=when, called=record.get("called") is True)
    if record.get("memory_miss") in ("no_memory", "visual_mismatch", "target_missing", "ambiguous", "no_progress"):
        entry["memory_miss"] = record["memory_miss"]
    if record.get("template_source") in ("none", "model", "inferred"):
        entry["template_source"] = record["template_source"]
    for name in ("target_box_supplied", "win_box_supplied"):
        if type(record.get(name)) is bool:
            entry[name] = record[name]
    if entry["outcome"] == "failed":
        entry.update(details(record.get("http_status"), record.get("provider_code"), record.get("provider_message")))
    # Keep IDs and relative ages paired and ordered exactly as sent to the model.
    ids, ages = record.get("frame_ids"), record.get("frame_ages_ms")
    if (type(ids) in (list, tuple) and type(ages) in (list, tuple) and 1 <= len(ids) == len(ages) <= 5
            and all(type(i) is int and 0 <= i < 2**53 for i in ids)
            and all(type(ms) is int and 0 <= ms <= 600_000 for ms in ages)):
        entry.update(frame_ids=list(ids), frame_ages_ms=list(ages))
    for name in ("duplicates", "span_ms", "input_tokens"):
        value = record.get(name)
        if type(value) is int and 0 <= value < 2**31:
            entry[name] = value
    cost = record.get("cost")
    if type(cost) in (float, int) and 0 <= cost < float("inf"):
        entry["cost"] = cost
    return entry


def recent_decisions(records, limit=MAX_DECISIONS):
    if type(records) is not list:
        return []
    return [item for record in records[-limit:] if (item := sanitize_decision(record))]


def purge_expired():
    """Retain episode and request counts after their image expires."""
    return ScreenIncident.objects.filter(
        screenshot__isnull=False, created__lte=timezone.now() - IMAGE_TTL).update(screenshot=None)


def _game_preview(image):
    if image is None:
        return None, None
    # These dependencies are only required by the worker. The web projection
    # shares the label allowlists and sanitizer without importing vision code.
    import cv2 as cv
    import numpy as np

    if (not isinstance(image, np.ndarray) or image.dtype != np.uint8
            or image.shape not in ((1200, 540, 3), (1600, 720, 3), (2400, 1080, 3))):
        return None, None
    from .diagnostic_image import sensitive

    preview = cv.resize(image, (540, 1200), interpolation=cv.INTER_AREA)
    if sensitive(preview):
        return None, None
    return preview, cv.resize(preview, (27, 60), interpolation=cv.INTER_AREA)


def _similar(left, right):
    if left is None or right is None:
        return left is right
    import cv2 as cv

    delta = cv.absdiff(left, right)
    return delta.mean() <= 9 and (delta.max(axis=2) > 32).mean() <= .08


def _jpeg(preview):
    if preview is None:
        return None
    import cv2 as cv

    for quality in (88, 74):
        ok, encoded = cv.imencode(".jpg", preview, [cv.IMWRITE_JPEG_QUALITY, quality])
        if ok and encoded.size <= MAX_IMAGE_BYTES:
            return encoded.tobytes()
    return None


class ScreenLog:
    """Track a consecutive unknown episode in one live worker execution."""

    def __init__(self, job_id, execution):
        try:
            self.job_id = UUID(str(job_id))
        except ValueError:
            self.job_id = None
        self.execution = execution
        self.counts = {}
        self.usage = {}
        self._sent_frames = set()
        self._battle_at = None
        self.round = "0"
        self.baseline = {}
        self.failed = False
        self.phase = "unknown"
        self._latest = None
        # Reserve room in the MCP's ten-entry window for recovery and its outcome.
        self._recent = deque(maxlen=8)
        self.known()

    def snapshot(self):
        row = self.usage.setdefault(self.round, {})
        for key in ("memory", "replayed", "replay_success", "local_waits", "wait_success",
                    "public_hits", "new_tiers", "nav_replays", *REPLAY_KEYS, *NAV_MISS_KEYS):
            row[key] = self.counts.get(key, 0) - self.baseline.get(key, 0)
        return {k: v.copy() for k, v in self.usage.items()}

    def start_round(self, number):
        self.snapshot()
        self._battle_at = None
        self.round = str(number)
        self.baseline = self.counts.copy()

    def battle_tick(self, at, *, local=True):
        """Attribute each observed interval once. Reconnects break the timeline."""
        previous = self._battle_at
        self._battle_at = at
        if at is None or previous is None:
            return
        ms = round(1000 * at) - round(1000 * previous)
        row = self.usage.setdefault(self.round, {})
        row["battle_ms"] = row.get("battle_ms", 0) + ms
        row["local_observe_ms"] = row.get("local_observe_ms", 0) + (ms if local else 0)

    def remember(self, image, phase=None):
        """Frames have their own buffers. No encoding, OCR or database work on the capture path."""
        self._latest = image
        if image is not None:
            self.failed = False
        else:
            self._recent.clear()
        if phase:
            self.phase = phase

    def known(self):
        self._incident = self._phase = self._signature = None

    def _authorized(self):
        # Match removal's Tenant -> Job lock order. No late observation may
        # recreate a deleted preview after the owner has removed the account.
        if not settings.CLOUD or not self.job_id or type(self.execution) is not str or not self.execution:
            return False
        jobs = Job.objects.filter(pk=self.job_id, execution=self.execution, active=True,
                                  result="running", action__in=("run", "link", "sync", "events")).exclude(stop="stop")
        tenant = Tenant.objects.select_for_update().filter(
            pk__in=jobs.values("tenant_id"), provider="vmos", enabled=True).only("provider", "handover").first()
        return bool(tenant and not tenant.removing and jobs.select_for_update().filter(tenant=tenant).exists())

    def unknown(self, phase, image=None, *, final=False):
        normalized = normalize_phase(phase)
        try:
            preview, signature = _game_preview(image)
            same = self._incident and self._phase == normalized and _similar(self._signature, signature)
            if same and (not final or preview is None):
                return
            data = _jpeg(preview)
        except Exception:
            # Extraction or encoding must not swallow the original error.
            same, signature, data = False, None, None
        with transaction.atomic():
            if not self._authorized():
                self.known()
                return
            if same and data:
                # Keep the decision history, replacing the episode's first image on failure.
                ScreenIncident.objects.filter(pk=self._incident, job_id=self.job_id).update(screenshot=data)
                self._signature = signature
                return
            history = list(self._recent)
            row = ScreenIncident.objects.create(job_id=self.job_id, phase=normalized, screenshot=data,
                                                decisions=history, attempts=sum(d["called"] for d in history))
            if data:
                older = ScreenIncident.objects.filter(job_id=self.job_id, screenshot__isnull=False).order_by("-id")
                ScreenIncident.objects.filter(pk__in=older.values("pk")[MAX_IMAGES:]).update(screenshot=None)
        self._recent.clear()
        self._incident, self._phase, self._signature = row.pk, normalized, signature

    def failure(self, phase, reason, image=None, *, elapsed_ms=0):
        """Keep diagnostic failures out of the control path. Never fetch another frame."""
        self.failed = True
        try:
            # VMOS can close ADB and report "off" before the caller sees the error.
            if phase in ("off", "shutdown", None):
                phase = self.phase
            self.unknown(phase, self._latest if image is None else image, final=True)
            self.decision(model="local", action="stop", outcome="failed", reason=reason,
                          elapsed_ms=elapsed_ms, called=False)
        except Exception:
            # A failing diagnostics store must never interrupt ADB cleanup or
            # retry an input. No exception text (which can contain user data).
            self.known()

    def decision(self, *, model, action, outcome, reason="", confidence=None, elapsed_ms=0, called=True,
                 frame_ids=None, frame_ages_ms=None, duplicates=None, span_ms=None, input_tokens=None, cost=None, phase=None,
                 http_status=None, provider_code=None, provider_message=None, memory_miss=None,
                 target_box_supplied=None, win_box_supplied=None, template_source=None):
        entry = sanitize_decision(dict(model=model, action=action, outcome=outcome, reason=reason,
                                       confidence=confidence, elapsed_ms=elapsed_ms, called=called,
                                       frame_ids=frame_ids, frame_ages_ms=frame_ages_ms, duplicates=duplicates,
                                       span_ms=span_ms, input_tokens=input_tokens, cost=cost,
                                       http_status=http_status, provider_code=provider_code, provider_message=provider_message,
                                       target_box_supplied=target_box_supplied, win_box_supplied=win_box_supplied,
                                       template_source=template_source,
                                       memory_miss=memory_miss, timestamp=timezone.now().isoformat()))
        # Count each response once, even when its screenshot or incident is discarded.
        if entry["called"] and entry["model"] == "google/gemini-4-neon":
            kind = "wait" if action == "wait" else "outcome" if phase == "results" else "navigation"
            row = self.usage.setdefault(self.round, {})
            # Sliding windows may resend earlier captures. Similar observations
            # omitted before submission (duplicates) are not part of this count.
            frames = entry.get("frame_ids", ())
            before = len(self._sent_frames)
            self._sent_frames.update(frames)
            repeated = len(frames) - (len(self._sent_frames) - before)
            for key, amount in (("calls", 1), (kind, 1), ("elapsed_ms", entry["elapsed_ms"]),
                                ("input_tokens", entry.get("input_tokens", 0)),
                                # Single-image requests outside MenuSession have no frame ID.
                                ("images_sent", len(frames) or 1), ("images_repeated", repeated),
                                ("unpriced", int("cost" not in entry)),
                                ("micro_usd", round(entry.get("cost", 0) * 1_000_000))):
                row[key] = row.get(key, 0) + amount
        if not self._incident:
            # Preflight rejection has no model input. Keep its reason without inventing a frame.
            if "frame_ids" in entry or not entry["called"] and entry["reason"]:
                self._recent.append(entry)
            return
        with transaction.atomic():
            if not self._authorized():
                self.known()
                return
            row = ScreenIncident.objects.select_for_update().defer("screenshot").get(
                pk=self._incident, job_id=self.job_id)
            row.decisions = (row.decisions + [entry])[-MAX_DECISIONS:]
            row.attempts += int(entry["called"])
            row.save(update_fields=["decisions", "attempts", "updated"])
