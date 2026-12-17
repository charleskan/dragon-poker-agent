"""Real API, dispatch, persistence and rental transitions with an offline VMOS."""
from datetime import timedelta
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import cv2 as cv
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from drapo.registration import Unrecognized
from . import dispatch, jobs, pool_secret
from .models import Job, Membership, PoolCredential, PoolSlot
from .test_vmos_cloud import Offline, pad
from .tests import fixtures, launch_data, send, synthetic_identity, url
from .vmos import DayOffer, InventoryError
from .vmos_runtime import Rental, daily
from .vmos_delivery import Delivery


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class PoolTest(TestCase):
    def setUp(self):
        fixtures(self)
        self.cloud = Offline()
        self.enterContext(patch.dict(os.environ, VMOS_CREDENTIALS=json.dumps({"secret": "synthetic" * 5})))
        self.enterContext(patch("portal.dispatch.invoke"))
        self.enterContext(patch.object(self.cloud, "quote", return_value=DayOffer(17, 374, 1200, True)))
        self.enterContext(patch("portal.dispatch.vmos_catalogue", side_effect=lambda: {
            "plans": self.cloud.pool_plans(self.cloud.offer())}))
        Membership.objects.create(tenant=self.other, user=self.u, operate=True)
        self.enrol(self.t)
        self.enrol(self.other)

    def enrol(self, t, shared=False):
        data = dict(action="enrol", revision=t.revision, owner=self.u.pk, shared=shared, confirmed=True)
        response = send(self.admin, url(t, "pool"), data)
        self.assertEqual(response.status_code, 200, response.content)
        t.refresh_from_db()

    def approve(self, shared=False, days=1):
        data = dict(id=str(uuid4()), owner=None if shared else self.u.pk, confirmed=True, shared=shared,
                    days=days, price=100 if days == 1 else 374, sku=13 if days == 1 else 17)
        result = send(self.admin, "/api/admin/pool/capacity", data)
        self.assertEqual(result.status_code, 200, result.content)
        return data

    def launch(self, t, action="link", count=1):
        t.refresh_from_db()
        extra = {"poolConsent": t.pool["grant"]} if action == "link" else {}
        body = launch_data(t, action, count=count, confirmed=True, **extra)
        response = send(self.client, url(t, "launch"), body)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["job"], send(self.client, url(t, "launch"), body).json()["job"])
        return Job.objects.get(pk=response.json()["job"])

    def claim(self):
        with transaction.atomic():
            dispatch.lock()
            job, = dispatch._claim("worker", 4)
        t = job.tenant
        tag = synthetic_identity()
        if t.pk != self.t.pk:
            tag = type(tag)(cv.imencode(".png", cv.flip(tag.label, 1))[1].tobytes())
        who = SimpleNamespace(stop=self.cloud.stop, action=job.action, execution="worker", job_id=job.pk,
                              tenant=t, update=Mock(), new_identity=tag, activities=None, quests={},
                              pool_closed=True)
        return job, Rental(t, who, self.cloud)

    def complete(self, job, rental, count=1, **changes):
        t = rental.t
        if job.action == "link":
            Delivery(t, job.pk, "worker").check()
            rental.runner.pool_secret = pool_secret.seal(t, [t.character, "synthetic-pass"], job.pk)
        if job.options["vmosTransfer"]:
            rental.update(transfer_sent=True)
            rental.update(download_sent=True)
            rental.update(verified=True)
        detail = dict(job.detail, result="success", done=count if job.action == "run" else 0,
                      phase="off", **changes)
        jobs.persist(job, rental.runner, "end", detail, {"state": "leased"}, t.profile)
        job.refresh_from_db()
        t.refresh_from_db()

    def link(self, t):
        self.launch(t)
        job, rental = self.claim()
        rental.prepare()
        self.complete(job, rental)
        self.assertEqual(job.result, "success", job.detail)
        t.refresh_from_db()
        return t.device

    def test_consent_spending_and_opaque_slot(self):
        data = self.approve()
        for user, code in ((self.admin, 409), (self.client, 403)):
            self.assertEqual(send(user, "/api/admin/pool/capacity", data).status_code, code)
        self.assertEqual(send(self.admin, "/api/admin/pool/capacity",
                              dict(data, price=101, id=str(uuid4()))).status_code, 409)
        self.assertEqual(send(self.client, url(self.t, "launch"), launch_data(self.t, "link")).status_code, 400)
        self.assertEqual(self.client.get("/api/admin/pool").status_code, 403)
        self.assertEqual(PoolSlot.objects.count(), 1)
        self.assertFalse(self.cloud.submissions)
        self.link(self.t)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        raw = PoolCredential.objects.get().sealed
        self.assertNotIn(b"synthetic-pass", bytes(raw))
        self.assertNotIn("synthetic-pass", str(self.client.get("/api/console").json()))
        self.assertNotIn(self.t.device, str(self.admin.get("/api/admin/pool").json()))
        self.t.pool["grant"] = "another"
        with self.assertRaises(Unrecognized):
            pool_secret.read(self.t)

    def test_reuse_and_switch_a_b_a(self):
        self.approve()
        device = self.link(self.t)
        self.launch(self.t, "run")
        a, first = self.claim()
        first.prepare()
        self.assertFalse(a.options["vmosTransfer"])
        self.assertFalse(first.just_restored)
        self.launch(self.other)
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 3))
        self.complete(a, first)
        b, second = self.claim()
        second.prepare()
        self.assertTrue(second.just_restored)
        self.complete(b, second)
        self.t.refresh_from_db()
        self.assertIsNone(self.t.device)
        self.assertTrue(self.client.get(url(self.t)).json()["linked"])
        self.launch(self.t, "run")
        c, third = self.claim()
        third.prepare()
        self.assertEqual(third.t.device, device)
        self.assertEqual(third.receive(time.monotonic()+1, None, None), ["Rowan", "synthetic-pass"])
        self.complete(c, third)
        self.assertEqual(c.result, "success")
        self.assertEqual([s for s, _ in self.cloud.submissions],
                         ["createMoneyOrder", "clonePadBackup", "clonePadBackup", "clonePadBackup"])

    def test_resume_only_after_confirmed_return(self):
        self.approve()
        self.link(self.t)
        task = self.launch(self.t, "run", 3)
        job, first = self.claim()
        first.prepare()
        first.runner.pool_drain = True
        self.complete(job, first, 1)
        self.assertTrue(job.active)
        self.assertEqual(job.detail["done"], 1)
        self.assertEqual(job.detail["phase"], "migrating")
        self.assertEqual(PoolSlot.objects.get().state, "retired")
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 1))
        self.approve()
        self.cloud.created = pad("replacement")
        nxt, second = self.claim()
        self.assertEqual(nxt.pk, task.pk)
        second.prepare()
        self.complete(nxt, second, 2)
        self.assertFalse(nxt.active)
        self.assertEqual((nxt.detail["count"], nxt.detail["done"]), (3, 3))
        self.assertEqual(nxt.result, "success")

    def test_wait_cancel_scope_and_expired_authorization(self):
        self.approve(shared=True)
        self.approve()
        PoolSlot.objects.filter(owner=self.u).update(approved_until=timezone.now()-timedelta(seconds=1))
        task = self.launch(self.t)
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 1))
        task.refresh_from_db()
        self.assertEqual(task.detail["phase"], "waiting")
        self.assertTrue(dispatch.stop(task.pk, "stop"))
        self.assertFalse(Job.objects.get(pk=task.pk).active)
        self.assertFalse(self.cloud.submissions)

    def test_ambiguous_restore_fenced_and_interrupted_job_preserved(self):
        self.approve()
        self.launch(self.t)
        job, rental = self.claim()
        self.cloud.lost_restore = True
        with self.assertRaises(InventoryError):
            rental.prepare()
        dispatch.fail_pool(job.pk, "worker")
        self.assertEqual(PoolSlot.objects.get().state, "quarantined")
        self.t.refresh_from_db()
        self.assertTrue(self.t.pool["paused"])
        self.assertFalse(PoolCredential.objects.exists())
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_intervention_blocks_until_resume_and_revocation_forgets(self):
        self.approve()
        self.link(self.t)
        self.launch(self.t, "run")
        job, rental = self.claim()
        rental.prepare()
        rental.runner.pool_conflict = True
        self.complete(job, rental, 0)
        self.assertEqual(job.detail["phase"], "paused")
        self.t.refresh_from_db()
        self.assertEqual(send(self.client, url(self.t, "launch"), launch_data(self.t, "run")).status_code, 403)
        for action in ("resume", "revoke"):
            reply = send(self.client, url(self.t, "pool"), dict(action=action, revision=self.t.revision))
            self.assertEqual(reply.status_code, 200, reply.content)
            self.t.refresh_from_db()
        self.assertFalse(PoolCredential.objects.exists())
        self.assertFalse(self.t.pool)
        self.assertEqual(PoolSlot.objects.get().state, "quarantined")

    def test_monthly_exact_order_only_and_no_auto_renew(self):
        self.approve(days=30)
        self.cloud.created["signExpirationTime"] += 29*86400000
        self.assertFalse(daily(self.cloud.created))
        original = self.cloud.lookup
        def lookup(order):
            data = original(order)
            data["orders"][0]["payPrice"] = 374
            return data
        self.cloud.lookup = lookup
        self.link(self.t)
        name, data = self.cloud.submissions[0]
        self.assertEqual((name, data["goodId"], data["autoRenew"]), ("createMoneyOrder", 17, False))

    def test_pause_active_role_stops_while_retaining_closed_slot(self):
        self.approve()
        self.link(self.t)
        self.launch(self.t, "run", 3)
        job, rental = self.claim()
        rental.prepare()
        self.t.refresh_from_db()
        reply = send(self.client, url(self.t, "pool"), dict(action="pause", revision=self.t.revision))
        self.assertEqual(reply.status_code, 200)
        rental.runner.pool_drain = True
        self.complete(job, rental, 1)
        self.assertFalse(job.active)
        self.assertEqual(job.result, "stopped")
        self.assertEqual(PoolSlot.objects.get().state, "idle")
        self.assertTrue(rental.t.pool["paused"])

    def test_duplicate_account_rejected_before_input_and_interruption_keeps_progress(self):
        self.approve()
        self.link(self.t)
        self.approve()
        self.launch(self.other)
        other, rental = self.claim()
        with self.assertRaises(Unrecognized):
            pool_secret.seal(rental.t, ["Rowan", "other-password"], other.pk)
        dispatch.fail_pool(other.pk, "worker")
        self.launch(self.t, "run", 3)
        job, rental = self.claim()
        jobs.persist(job, rental.runner, "progress", dict(job.detail, done=1), {}, self.t.profile)
        dispatch.fail_pool(job.pk, "worker")
        job.refresh_from_db()
        self.assertEqual(job.detail["done"], 1)
        self.assertEqual(job.detail["phase"], "paused")
        self.assertFalse(job.active)
        self.assertFalse(job.options)

    def test_expiring_slot_retired_before_another_battle(self):
        self.approve()
        self.link(self.t)
        PoolSlot.objects.update(expires=timezone.now()+timedelta(minutes=3))
        task = self.launch(self.t, "run", 2)
        with transaction.atomic():
            self.assertEqual(dispatch._claim("worker", 4), [])
        self.assertEqual(PoolSlot.objects.get().state, "retired")
        task.refresh_from_db()
        self.assertTrue(task.active)
        self.assertEqual(task.detail["phase"], "waiting")
        self.assertEqual(len(self.cloud.submissions), 2)
