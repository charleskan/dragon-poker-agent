"""Unknown episodes and bounded screenshots, using synthetic public frames."""
from datetime import datetime, timedelta
from threading import Event
from unittest.mock import Mock, patch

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

MODEL = "google/gemini-4-neon"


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

    def event_visit(self):
        from drapo.device import Frame, PACKAGE
        from .vmos_visit import VmosLabels, VmosVisit

        self.job.action = "events"
        self.job.save(update_fields=["action"])
        visit = VmosVisit(Mock(), Mock(), events_only=True)
        visit.runner = Mock(screen_log=self.log)
        visit.phone = Mock()
        visit.phone.cmd.return_value = b"mInputShown=false"
        visit.sequence = 5
        visit.scan_stage = "event_list"
        visit.identity.owns.return_value = True
        labels = VmosLabels(self.public, [dict(text="チャレンジダンジョン", confidence=.95, x=110, y=352, w=210, h=18)])
        visit.note_menu_frame(Frame(self.public, PACKAGE, 1080, 2400, 5), labels, visit.scan_stage)
        return visit

    def test_partial_scan_saves_the_current_full_menu_for_its_job(self):
        visit = self.event_visit()
        with patch("portal.vmos_visit._event_footer", return_value=True):
            visit._scan_failure("menu_changed")
        row = self.job.screen_incidents.get()
        self.assertEqual((row.phase, row.attempts, row.decisions[0]["reason"]), ("event_list", 0, "menu_changed"))
        image = cv.imdecode(np.frombuffer(row.screenshot, np.uint8), cv.IMREAD_COLOR)
        self.assertGreater(image[:110].min(), 170)
        self.assertGreater(image[-110:].min(), 170)
        self.assertGreater(image[560:620].std(), 20)
        self.assertEqual(self.public[0, 0].tolist(), [180, 180, 180])
        visit.phone.act.assert_not_called()
        visit.phone.observe.assert_not_called()

    def test_stale_unowned_or_private_menu_does_not_reuse_the_last_public_image(self):
        for state in ("stale", "role", "keyboard", "unknown", "protected", "no_footer"):
            with self.subTest(state=state):
                self.log.known()
                self.log.unknown("event_list", self.public)
                visit = self.event_visit()
                if state == "stale":
                    visit.sequence += 1
                if state == "role":
                    visit.identity.owns.return_value = False
                if state in ("keyboard", "unknown"):
                    visit.phone.cmd.return_value = b"mInputShown=true" if state == "keyboard" else b""
                with patch("portal.vmos_visit._event_footer", return_value=state != "no_footer"):
                    visit._scan_failure("menu_unverified", protected=state == "protected")
                row, previous = self.job.screen_incidents.order_by("-pk")[:2]
                self.assertIsNone(row.screenshot)
                self.assertEqual(row.decisions[0]["reason"], "menu_unverified")
                self.assertIsNotNone(previous.screenshot)
                self.assertEqual(previous.decisions, [])

    def test_only_gameplay_phases_accept_images(self):
        for phase in ("login", "transfer", "download", "unknown", "payment", "invalid"):
            with self.subTest(phase=phase):
                self.log.known()
                self.log.unknown(phase, self.public)
                self.assertIsNone(self.job.screen_incidents.first().screenshot)
                self.log.failure(phase, "menu_unverified", self.public)
                row = self.job.screen_incidents.first()
                self.assertIsNone(row.screenshot)
                self.assertEqual(row.decisions[0]["reason"], "menu_unverified")

    def test_local_protection_withholds_pixels_even_in_game_and_diagnostic_errors_do_not_escape(self):
        self.log.failure("home", "protected", self.public)
        self.assertIsNone(self.job.screen_incidents.get().screenshot)
        with patch.object(self.log, "unknown", side_effect=RuntimeError("sensitive")):
            self.log.failure("battle", "stream_error")
        self.assertEqual(self.job.screen_incidents.count(), 1)
        self.assertTrue(self.log.failed)

    def test_model_stop_keeps_the_locally_checked_frame_for_review(self):
        self.log.unknown("menu", self.public)
        self.log.decision(model=MODEL, action="stop", outcome="stopped", reason="risk")
        row = self.job.screen_incidents.get()
        self.assertIsNotNone(row.screenshot)
        self.assertEqual(row.decisions[0]["reason"], "risk")

    def test_first_frame_survives_similar_observations_and_execution_confirmation(self):
        self.log.unknown("home", self.public)
        initial = self.job.screen_incidents.get()
        self.assertIsNotNone(initial.screenshot)
        self.assertEqual((initial.attempts, initial.decisions), (0, []))
        self.log.decision(model=MODEL, action="notice", outcome="proposed", confidence=.975, elapsed_ms=205)
        variant = self.public.copy()
        variant[300:320, 200:260] = 20
        self.log.unknown("home", variant)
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

    def test_valid_viewports_yield_readable_full_jpeg_without_modifying_source(self):
        for size in ((540, 1200), (720, 1600), (1080, 2400)):
            with self.subTest(size=size):
                original = cv.resize(self.public, size)
                self.log.known()
                self.log.unknown("battle", original)
                data = self.job.screen_incidents.first().screenshot
                self.assertLessEqual(len(data), MAX_IMAGE_BYTES)
                self.assertEqual(bytes(data[:3]), b"\xff\xd8\xff")
                restored = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
                self.assertEqual(restored.shape, (1200, 540, 3))
                self.assertEqual(original[0, 0].tolist(), [180, 180, 180])
                self.assertGreater(restored[:30].min(), 170)
                self.assertGreater(restored[:64, :124].min(), 170)
                self.assertGreater(restored[-16:].min(), 170)
                self.assertGreater(restored[560:620].std(), 20)

    def test_withheld_or_invalid_image_never_copies_pixels_or_private_text(self):
        self.log.unknown("menu")
        self.log.unknown("menu", np.zeros((1200, 540, 4), np.uint8))
        self.log.unknown("menu", self.public.astype(float))
        self.log.unknown("menu", b"private")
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
            ScreenLog(self.job.pk, execution).unknown("home", self.public)
        with override_settings(CLOUD=False):
            self.log.unknown("home", self.public)
        for changes in (dict(provider="clousd"), dict(enabled=False), dict(handover={"removing": True})):
            Tenant.objects.filter(pk=self.t.pk).update(**changes)
            self.log.unknown("home", self.public)
            self.t.save()
        self.assertFalse(ScreenIncident.objects.exists())
        self.log.unknown("home", self.public)
        Job.objects.filter(pk=self.job.pk).update(execution="next")
        self.log.decision(model=MODEL, action="stop", outcome="stopped")
        self.log.unknown("battle", self.public)
        self.assertFalse(self.job.screen_incidents.get().decisions)
        Job.objects.filter(pk=self.job.pk).update(execution="cloud", active=False)
        self.log.unknown("menu", self.public)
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
