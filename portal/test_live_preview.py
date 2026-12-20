"""Private per-run previews with a synthetic tenant, lease and screenshot."""
from datetime import timedelta
from time import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import cv2 as cv
import numpy as np
from django.contrib.auth.models import User
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone
from fastapi.testclient import TestClient

from . import dispatch, views, vmos_preview
from .mcp_server import tools
from .models import Dispatch, Job, PoolSlot, Tenant
from .pool_api import new_pool
from .tests import FAST, STRONG, fixtures, send, synthetic_identity, url


PHOTO = cv.imencode(".jpg", np.zeros((800, 360, 3), np.uint8))[1].tobytes()
URL = "https://edge-hk-04.armcloud.net/private-url"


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
        self.body = dict(job=str(self.job.pk))

        self.fetch = self.enterContext(patch("portal.live_preview.requests.get"))
        self.fetch.return_value.status_code = 200
        self.fetch.return_value.content = PHOTO

    def poll(self, status=200):
        response = send(self.client, self.path, self.body)
        self.assertEqual(response.status_code, status)
        self.assertIn("no-store", response["Cache-Control"])
        if status == 200:
            self.assertEqual(response["Content-Type"], "image/jpeg")
            self.assertEqual(response.content, PHOTO)
        elif status == 204:
            self.assertEqual(response.content, b"")

    def sign(self):
        self.poll(204)
        with patch("portal.vmos_runtime.Client.worker") as client, patch(
                "portal.vmos_preview.preview_url", return_value=(URL, int((time()+600)*1000))) as issue:
            vmos_preview.issue(self.job.pk, "worker")
            client.return_value.resolve.assert_called_once()
            issue.assert_called_once()

    def test_dispatcher_issues_only_on_request_and_retries_restoring_device(self):
        runner = SimpleNamespace()
        active = {self.job.pk: (runner, None)}
        dispatch._commands(active, "worker")
        self.assertFalse(hasattr(runner, "preview_signer"))
        self.poll(204)
        with patch("portal.vmos_runtime.Client.worker") as client:
            client.return_value.resolve.side_effect = vmos_preview.InventoryError("restoring")
            dispatch._commands(active, "worker")
            runner.preview_signer.join(5)
            client.return_value.resolve.assert_called_once()
        self.job.refresh_from_db()
        self.assertNotIn("requested", self.job.options["preview"])
        self.poll(204)
        with patch("portal.live_preview.time", return_value=time()+5):
            self.sign()
        self.poll()

    def test_assignment_to_release(self):
        self.sign()
        self.fetch.assert_not_called()
        for action, phase in [("link", "restore"), ("link", "transfer"), ("events", "events"),
                              ("sync", "login"), ("run", "navigate"), ("run", "battle"), ("run", "results")]:
            Job.objects.update(action=action, detail=dict(phase=phase))
            self.poll()
        self.assertEqual(self.fetch.call_count, 7)
        self.assertEqual(self.fetch.call_args.args, (URL,))
        self.assertFalse(self.fetch.call_args.kwargs["allow_redirects"])
        Job.objects.update(active=False)
        self.poll(403)

    def test_wait_without_device_and_discard_inflight_handoff(self):
        Tenant.objects.filter(pk=self.t.pk).update(device="")
        self.poll(204)
        self.job.refresh_from_db()
        self.assertNotIn("preview", self.job.options)
        self.t.save()
        self.sign()
        def swap(*args, **kwargs):
            Tenant.objects.filter(pk=self.t.pk).update(device="phone-b")
            return self.fetch.return_value
        self.fetch.side_effect = swap
        self.poll(204)
        self.poll(204)
        self.fetch.assert_called_once()
        self.job.refresh_from_db()
        self.assertEqual(self.job.options["preview"], dict(requested=True, device="phone-b"))

    def test_expired_link_and_non_images(self):
        self.sign()
        self.fetch.return_value.content = b"unavailable"
        self.poll(204)
        self.fetch.return_value.status_code = 403
        self.poll(204)
        self.poll(204)
        self.assertEqual(self.fetch.call_count, 2)
        self.job.refresh_from_db()
        self.assertNotIn("url", self.job.options["preview"])

    def test_access_follows_existing_account_permissions(self):
        stranger = Client()
        stranger.force_login(User.objects.create_user("other-player"))
        for client in (Client(), self.admin, stranger):
            self.assertIn(send(client, self.path, self.body).status_code, (401, 403, 404))
        self.assertEqual(self.client.get(self.path).status_code, 405)
        for body in (dict(job="invalid"), dict(self.body, device="x")):
            self.assertEqual(send(self.client, self.path, body).status_code, 400)
        with self.settings(CLOUD=False):
            self.poll(403)
        self.assertEqual(send(self.client, self.path, dict(job=str(uuid4()))).status_code, 403)
        self.t.owner = None
        self.t.handover.pop("pool")
        self.t.save()
        self.sign()
        self.poll()
        self.grant.operate = False
        self.grant.save()
        self.poll(403)

    def test_preview_never_enters_progress_snapshots_mcp_or_history(self):
        self.sign()
        self.poll()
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
            for private in (URL, "armcloud.net", "jpeg", "capturedAt"):
                self.assertNotIn(private, str(projection))
