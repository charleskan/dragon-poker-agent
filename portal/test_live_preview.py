"""Private per-run previews with a synthetic tenant, lease and screenshot."""
from base64 import b64encode
from datetime import timedelta
from uuid import uuid4

import cv2 as cv
import numpy as np
from django.contrib.auth.models import User
from django.db import transaction
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone
from fastapi.testclient import TestClient

from . import live_preview, views
from .mcp_server import tools
from .models import Dispatch, Job, LivePreview, PoolSlot, Tenant
from .pool_api import new_pool
from .preview_image import MAX_PREVIEW_BYTES
from .tests import FAST, STRONG, fixtures, send, synthetic_identity, url


PHOTO = cv.imencode(".jpg", np.zeros((560, 360, 3), np.uint8))[1].tobytes()
WAIT = dict(capturedAt=None, ageMs=None, jpeg=None)


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="web", PASSWORD_HASHERS=FAST)
class PreviewTests(TransactionTestCase):
    def setUp(self):
        fixtures(self)
        slot = uuid4()
        expires = timezone.now() + timedelta(hours=2)
        self.t.owner, self.t.provider, self.t.device = self.u, "vmos", "synthetic-device"
        self.t.signature = synthetic_identity().raw
        self.t.handover = dict(
            pool=dict(new_pool(self.u), saved=True, bound=True),
            vmos=dict(order="dp" + slot.hex, assigned=self.t.device, expires=expires.isoformat(),
                      submitted=True, clone_sent=True, restored=True, transfer_sent=True,
                      transfer_confirmed=True, verified=True, template="a" * 64, days=1, sku=13, price=100))
        self.t.save()
        Dispatch.objects.create(pk=1, execution="worker")
        self.job = Job.objects.create(
            tenant=self.t, actor=self.u, action="run", result="running", execution="worker",
            detail=dict(phase="battle"), options=dict(pool=self.t.pool["grant"], slot=str(slot)))
        PoolSlot.objects.create(pk=slot, tenant=self.t, job=self.job, sponsor=self.u, device=self.t.device,
                                expires=expires, template="a" * 64, days=1, sku=13, price=100)
        self.path = url(self.t, "live-screen")
        self.body = dict(job=str(self.job.pk), after=None)

    def poll(self, after=None):
        response = send(self.client, self.path, dict(self.body, after=after))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        return response.json()

    def request_frame(self):
        self.assertEqual(self.poll(), WAIT)
        return LivePreview.objects.get(job=self.job).scope

    def publish(self, scope, image=PHOTO, captured=None):
        with self.settings(COMPONENT="worker", SECRET_KEY="separate-worker-key" * 4):
            return live_preview.publish(self.job.pk, scope, captured or timezone.now(), image)

    def test_on_demand_only_one_image_and_no_retransmission(self):
        self.publish("a" * 64)
        self.assertFalse(LivePreview.objects.exists())
        scope = self.request_frame()
        live_preview.publish(self.job.pk, scope, timezone.now(), PHOTO)  # Web cannot publish.
        self.assertEqual(self.poll(), WAIT)
        at = timezone.now()
        self.assertTrue(self.publish(scope, captured=at))
        self.assertFalse(self.publish(scope, captured=at - timedelta(seconds=1)))
        first = self.poll()
        self.assertEqual(first["capturedAt"], at.isoformat())
        self.assertEqual(first["jpeg"], b64encode(PHOTO).decode())
        self.assertTrue(0 <= first["ageMs"] < 10_000)
        repeat = self.poll(first["capturedAt"])
        self.assertEqual(repeat["capturedAt"], first["capturedAt"])
        self.assertIsNone(repeat["jpeg"])
        self.assertEqual(LivePreview.objects.count(), 1)

    def test_only_owner_of_exact_job_can_request_or_read(self):
        stranger = Client()
        stranger.force_login(User.objects.create_user("other-player"))
        for client in (Client(), self.admin, stranger):
            self.assertIn(send(client, self.path, self.body).status_code, (401, 403, 404))
        self.assertEqual(self.client.get(self.path).status_code, 405)
        for body in (dict(self.body, job="invalid"), dict(self.body, after=[]), dict(self.body, device="x")):
            self.assertEqual(send(self.client, self.path, body).status_code, 400)
        with self.settings(CLOUD=False):
            self.assertEqual(send(self.client, self.path, self.body).status_code, 403)
        self.assertFalse(LivePreview.objects.exists())
        self.publish(self.request_frame())
        for client, path, body in ((self.admin, self.path, self.body),
                                   (stranger, self.path, self.body),
                                   (self.admin, url(self.other, "live-screen"), self.body),
                                   (self.client, self.path, dict(self.body, job=str(uuid4())))):
            self.assertIn(send(client, path, body).status_code, (403, 404, 409))

    def test_preview_never_enters_progress_snapshots_mcp_or_history(self):
        scope = self.request_frame()
        self.publish(scope)
        image = self.poll()["jpeg"]
        self.assertTrue(image)
        state, _ = views.snapshot(self.u, self.t.pk)
        detail = self.client.get(url(self.t)).json()
        for data in (detail, state["games"][0], state["progress"], self.client.get(url(self.t, "progress")).json()):
            self.assertTrue(data["canWatch"])
        admin = self.admin.get(url(self.t)).json()
        self.assertFalse(admin.get("canWatch"))
        self.owner.set_password(STRONG)
        self.owner.save()
        self.admin.force_login(self.owner)
        token = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        with TestClient(tools()) as service:
            result = service.get(f"/characters/{self.t.pk}/progress", headers={"Authorization": "Bearer " + token})
        self.assertTrue(result.json()["active"])
        Job.objects.filter(pk=self.job.pk).update(active=False, result="success")
        finished = self.client.get(url(self.t)).json()
        self.assertFalse(finished.get("canWatch"))
        self.assertEqual(finished["history"][0]["job"], str(self.job.pk))
        for projection in (state, detail, admin, result.json(), finished):
            for private in (scope, image, "jpeg", "capturedAt"):
                self.assertNotIn(private, str(projection))

    def test_expired_demand_and_invalid_images_do_not_revive_a_frame(self):
        scope = self.request_frame()
        old = timezone.now() - timedelta(seconds=11)
        self.publish(scope, captured=old)
        self.assertEqual(self.poll(), WAIT)
        for image in (b"<html>not an image", b"\xff\xd8\xff" + bytes(MAX_PREVIEW_BYTES) + b"\xff\xd9"):
            self.publish(scope, image)
            self.assertEqual(self.poll(), WAIT)
            LivePreview.objects.update(captured_at=timezone.now(), jpeg=image)
            self.assertEqual(self.poll(), WAIT)
        LivePreview.objects.update(captured_at=old, jpeg=PHOTO)
        self.assertEqual(self.poll(), WAIT)
        LivePreview.objects.update(until=old, captured_at=None, jpeg=None)
        self.publish(scope)
        self.assertFalse(LivePreview.objects.filter(jpeg__isnull=False).exists())
        self.assertEqual(self.poll(), WAIT)

    def test_late_frame_from_expired_viewer_cannot_cross_a_new_subscription(self):
        scope = self.request_frame()
        captured = timezone.now()
        LivePreview.objects.update(until=captured)
        self.assertEqual(self.request_frame(), scope)
        self.assertFalse(self.publish(scope, captured=captured))
        self.assertTrue(self.publish(scope))

    def test_assignment_change_under_the_same_job_and_execution_drops_prior_scope(self):
        scope = self.request_frame()
        self.publish(scope)
        self.assertTrue(self.poll()["jpeg"])
        self.t.revision += 1
        self.t.device = self.t.handover["vmos"]["assigned"] = "new-device"
        self.t.save()
        PoolSlot.objects.update(device=self.t.device)
        new = self.request_frame()
        self.assertNotEqual(scope, new)
        self.publish(scope)
        self.assertEqual(self.poll(), WAIT)
        self.publish(new)
        self.assertTrue(self.poll()["jpeg"])

    def test_read_and_publish_recheck_phase_authority_and_liveness(self):
        scope = self.request_frame()
        expiry = timezone.now() - timedelta(minutes=4)
        tenant = Tenant.objects.filter(pk=self.t.pk)
        lease = self.t.handover["vmos"]
        for rows, change in (
            (Job.objects, dict(stop="stop")), (Job.objects, dict(action="link")),
            (Job.objects, dict(actor=self.owner)), (Job.objects, dict(active=False)),
            (Dispatch.objects, dict(execution="replacement")), (Dispatch.objects, dict(updated=expiry)),
            (PoolSlot.objects, dict(expires=expiry)), (PoolSlot.objects, dict(state="idle")),
            (tenant, dict(handover=dict(self.t.handover, vmos=dict(lease, verified=False)))),
            (tenant, dict(handover=dict(self.t.handover, vmos=dict(lease, expires=expiry.isoformat())))),
            (tenant, dict(handover=dict(self.t.handover, pool=dict(self.t.pool, paused=True)))),
            (Job.objects, dict(detail={"phase": "transfer"})), (Job.objects, dict(detail={"phase": "off"})),
        ):
            with self.subTest(change=change), transaction.atomic():
                self.publish(scope)
                self.assertTrue(self.poll()["jpeg"])
                rows.update(**change)
                result = send(self.client, self.path, self.body)
                if "detail" in change:  # Still authorized but no longer in battle.
                    self.assertEqual(result.json(), WAIT)
                else:
                    self.assertEqual(result.status_code, 403)
                self.assertFalse(self.publish(scope))
                transaction.set_rollback(True)

    def test_dedicated_phone_needs_last_binding_and_current_membership(self):
        PoolSlot.objects.all().delete()
        self.t.owner = None
        self.t.handover = {"vmos": dict(imported=True, expires=self.t.handover["vmos"]["expires"])}
        self.t.save()
        Job.objects.update(options={})
        self.assertEqual(send(self.client, self.path, self.body).status_code, 403)
        Job.objects.create(tenant=self.t, actor=self.u, action="link", result="success", active=False)
        scope = self.request_frame()
        self.assertTrue(self.publish(scope))
        self.assertTrue(self.poll()["jpeg"])
        self.grant.operate = False
        self.grant.save()
        self.assertEqual(send(self.client, self.path, self.body).status_code, 403)
        self.assertFalse(self.publish(scope))
