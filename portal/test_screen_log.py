"""Unknown episodes and bounded screenshots, using synthetic public frames."""
from datetime import datetime, timedelta
from threading import Event
from unittest.mock import patch

import cv2 as cv
import numpy as np
from django.db import transaction
from django.db.models import Sum
from django.test import TestCase, override_settings
from django.utils import timezone

from . import dispatch, pool, screen_log
from .models import Dispatch, Job, ScreenIncident, Tenant
from .pool_api import new_pool
from .screen_log import IMAGE_TTL, MAX_IMAGE_BYTES, ScreenLog
from .tests import fixtures

MODEL = "google/gemini-3.5-flash"


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class ScreenLogTests(TestCase):
    def setUp(self):
        fixtures(self)
        self.t.owner, self.t.provider = self.u, "vmos"
        self.t.handover = {"pool": new_pool(self.u)}
        self.t.save()
        self.job = Job.objects.create(tenant=self.t, actor=self.u, action="run",
                                      execution="cloud", result="running")
        self.log = ScreenLog(self.job.pk, self.job.execution)
        self.public = np.full((1200, 540, 3), 180, np.uint8)
        cv.putText(self.public, "BEFORE", (50, 610), cv.FONT_HERSHEY_SIMPLEX, 1.2, (0, 0, 0), 2)

    def test_first_frame_survives_similar_observations_and_execution_confirmation(self):
        self.log.unknown("login", self.public)
        initial = self.job.screen_incidents.get()
        self.assertEqual((initial.attempts, initial.decisions), (0, []))
        self.log.decision(model=MODEL, action="notice", outcome="proposed", confidence=.975, elapsed_ms=205)
        variant = self.public.copy()
        variant[300:320, 200:260] = 20
        self.log.unknown("login", variant)
        self.log.decision(model=MODEL, action="notice", outcome="executed", called=False)
        row = self.job.screen_incidents.get()
        self.assertEqual((row.pk, row.screenshot), (initial.pk, initial.screenshot))
        self.assertEqual((row.attempts, len(row.decisions)), (1, 2))
        first, second = row.decisions
        self.assertEqual((first["model"], first["action"], first["outcome"]), (MODEL, "notice", "proposed"))
        self.assertEqual((first["confidence"], first["elapsed_ms"], first["called"]), (.975, 205, True))
        self.assertIsNotNone(datetime.fromisoformat(first["timestamp"]).tzinfo)
        self.assertFalse(second["called"])

    def test_changed_screen_changed_phase_and_known_boundary_open_new_episodes(self):
        self.log.unknown("battle", self.public)
        self.log.unknown("battle", self.public)
        dark = np.zeros_like(self.public)
        self.log.unknown("battle", dark)
        self.log.unknown("results", dark)
        self.log.known()
        self.log.decision(model=MODEL, action="wait", outcome="waiting")
        self.log.unknown("results", dark)
        self.assertEqual(list(self.job.screen_incidents.order_by("id").values_list("phase", flat=True)),
                         ["battle", "battle", "results", "results"])
        self.assertEqual(self.job.screen_incidents.aggregate(n=Sum("attempts"))["n"], 0)

    def test_valid_viewports_yield_readable_masked_jpeg_without_modifying_source(self):
        for size in ((540, 1200), (720, 1600), (1080, 2400)):
            with self.subTest(size=size):
                original = cv.resize(self.public, size)
                self.log.known()
                self.log.unknown("transfer", original)
                data = self.job.screen_incidents.first().screenshot
                self.assertLessEqual(len(data), MAX_IMAGE_BYTES)
                self.assertEqual(bytes(data[:3]), b"\xff\xd8\xff")
                restored = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
                self.assertEqual(restored.shape, (1200, 540, 3))
                self.assertEqual(original[0, 0].tolist(), [180, 180, 180])
                self.assertLess(restored[:30].max(), 8)
                self.assertLess(restored[:64, :124].max(), 8)
                self.assertLess(restored[-16:].max(), 8)
                self.assertGreater(restored[560:620].std(), 20)

    def test_withheld_or_invalid_image_never_copies_pixels_or_private_text(self):
        self.log.unknown("login")
        self.log.unknown("login", np.zeros((1200, 540, 4), np.uint8))
        self.log.unknown("login", self.public.astype(float))
        self.log.unknown("login", b"private")
        self.log.decision(model="private", action={"private": True}, outcome=["private"],
                          confidence=float("nan"), elapsed_ms=-1, reason="private", called=False)
        row = self.job.screen_incidents.get()
        self.assertIsNone(row.screenshot)
        self.assertNotIn("private", str(row.decisions))
        self.assertEqual(row.attempts, 0)
        entry, = row.decisions
        self.assertEqual((entry["action"], entry["outcome"], entry["confidence"], entry["elapsed_ms"]),
                         ("unknown", "failed", None, 0))
        self.log.unknown("private", self.public)
        invalid = self.job.screen_incidents.first()
        self.assertEqual(invalid.phase, "unknown")
        self.assertIsNone(invalid.screenshot)

    def test_execution_and_tenant_checks_fence_late_workers(self):
        for execution in ("", None, "other"):
            ScreenLog(self.job.pk, execution).unknown("login", self.public)
        with override_settings(CLOUD=False):
            self.log.unknown("login", self.public)
        for changes in (dict(provider="clousd"), dict(enabled=False), dict(handover={"removing": True})):
            Tenant.objects.filter(pk=self.t.pk).update(**changes)
            self.log.unknown("login", self.public)
            self.t.save()
        self.assertFalse(ScreenIncident.objects.exists())
        self.log.unknown("login", self.public)
        Job.objects.filter(pk=self.job.pk).update(execution="next")
        self.log.decision(model=MODEL, action="stop", outcome="stopped")
        self.log.unknown("download", self.public)
        self.assertFalse(self.job.screen_incidents.get().decisions)
        Job.objects.filter(pk=self.job.pk).update(execution="cloud", active=False)
        self.log.unknown("transfer", self.public)
        self.assertEqual(self.job.screen_incidents.count(), 1)

    @patch("portal.screen_log.MAX_IMAGES", 2)
    def test_image_cap_does_not_clip_episode_or_decision_counts(self):
        for _ in range(4):
            self.log.known()
            self.log.unknown("menu", self.public)
            for _ in range(3):
                self.log.decision(model=MODEL, action="wait", outcome="waiting")
        rows = self.job.screen_incidents.all()
        self.assertEqual(rows.count(), 4)
        self.assertEqual(rows.aggregate(n=Sum("attempts"))["n"], 12)
        self.assertEqual([bool(s) for s in rows.values_list("screenshot", flat=True)], [True, True, False, False])
        self.job.delete()
        self.assertFalse(ScreenIncident.objects.exists())

    def test_worker_purge_expires_only_old_images_and_preserves_decisions(self):
        self.log.unknown("home", self.public)
        self.log.decision(model=MODEL, action="rescan", outcome="waiting")
        self.job.screen_incidents.update(created=timezone.now()-IMAGE_TTL-timedelta(minutes=1))
        self.log.unknown("sync", self.public)
        Dispatch.objects.create(pk=1, execution="starting")
        with patch("portal.dispatch.close_old_connections"), patch("django.db.connections.close_all"):
            dispatch.serve("worker", Event(), pause=0)
        fresh, old = self.job.screen_incidents.all()
        self.assertIsNotNone(fresh.screenshot)
        self.assertIsNone(old.screenshot)
        self.assertEqual((old.attempts, len(old.decisions)), (1, 1))
        self.assertEqual(screen_log.purge_expired(), 0)

    def test_account_removal_erases_image_and_blocks_late_observations(self):
        self.log.unknown("events", self.public)
        with transaction.atomic():
            dispatch.lock()
            pool.remove(Tenant.objects.select_for_update().get(pk=self.t.pk))
        self.log.unknown("sync", self.public)
        self.log.decision(model="local", action="stop", outcome="rejected", called=False)
        row = self.job.screen_incidents.get()
        self.assertIsNone(row.screenshot)
        self.assertFalse(row.decisions)
