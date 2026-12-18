"""VMOS diagnostics. Keep the latest game frame with its job until an error occurs."""
from datetime import UTC, datetime, timedelta
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Job, ScreenIncident, Tenant

IMAGE_TTL = timedelta(days=7)
MAX_IMAGES = 32
MAX_IMAGE_BYTES = 512 * 1024
PHASES = frozenset(("home", "everyone", "areas", "stage", "confirm", "battle", "results", "return",
                    "menu", "sync", "events", "event_list", "collab", "difficulty", "return_home",
                    "transfer", "login", "download", "unknown"))
MODELS = frozenset(("google/gemini-4-neon", "typesafe/jev-1.16", "agent", "local"))
ACTIONS = frozenset(("wait", "notice", "download", "transfer", "stop", "unknown", "rescan"))
OUTCOMES = frozenset(("proposed", "executed", "stopped", "waiting", "rejected", "failed"))
REASONS = frozenset(("", "risk", "protected", "timeout", "low_confidence", "unavailable", "invalid",
                     "stale", "duplicate", "cancelled", "no_action", "blocked", "unknown", "limit",
                     "menu_unverified", "menu_changed", "model_disagreement", "unconfirmed_input",
                     "incomplete_tiers", "no_recognized_action", "home_unverified", "stp_unverified",
                     "stp_unavailable", "cost_changed", "clear_unverified", "quest_closed", "defeat",
                     "session_conflict", "login_unavailable", "unknown_screen", "recovery_unverified",
                     "stream_error", "setup_error", "worker_error", "profile_unverified"))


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
    return dict(model=_enum(record.get("model"), MODELS, "agent"),
                action=_enum(record.get("action"), ACTIONS, "unknown"),
                outcome=_enum(record.get("outcome"), OUTCOMES, "failed"),
                reason=_enum(record.get("reason", ""), REASONS, "invalid"),
                confidence=round(confidence, 4) if type(confidence) in (float, int) and 0 <= confidence <= 1 else None,
                elapsed_ms=elapsed if type(elapsed) is int and 0 <= elapsed <= 600_000 else 0,
                timestamp=when, called=record.get("called") is True)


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
        self.failed = False
        self.phase = "unknown"
        self._latest = None
        self.known()

    def remember(self, image, phase=None):
        """Frames have their own buffers. No encoding, OCR or database work on the capture path."""
        self._latest = image
        if image is not None:
            self.failed = False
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
            row = ScreenIncident.objects.create(job_id=self.job_id, phase=normalized, screenshot=data)
            if data:
                older = ScreenIncident.objects.filter(job_id=self.job_id, screenshot__isnull=False).order_by("-id")
                ScreenIncident.objects.filter(pk__in=older.values("pk")[MAX_IMAGES:]).update(screenshot=None)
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

    def decision(self, *, model, action, outcome, reason="", confidence=None, elapsed_ms=0, called=True):
        if not self._incident:
            return
        entry = sanitize_decision(dict(model=model, action=action, outcome=outcome, reason=reason,
                                       confidence=confidence, elapsed_ms=elapsed_ms, called=called,
                                       timestamp=timezone.now().isoformat()))
        with transaction.atomic():
            if not self._authorized():
                self.known()
                return
            row = ScreenIncident.objects.select_for_update().defer("screenshot").get(
                pk=self._incident, job_id=self.job_id)
            row.decisions.append(entry)
            row.attempts += int(entry["called"])
            row.save(update_fields=["decisions", "attempts", "updated"])
