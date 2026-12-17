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
from .models import Job, PoolCredential, PoolSlot, Tenant
from .test_vmos_cloud import Offline, pad
from .tests import fixtures, launch_data, send, synthetic_identity, url
from .vmos import DayOffer, InventoryError
from .vmos_runtime import Rental
from .vmos_delivery import Delivery


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class PoolTest(TestCase):
    def setUp(self):
        fixtures(self)
        self.cloud = Offline()
        self.enterContext(patch.dict(os.environ, VMOS_CREDENTIALS=json.dumps({"secret": "synthetic" * 5})))
        self.enterContext(patch("portal.dispatch.invoke"))
        self.t = self.account("Rowan", "主號")
        self.other = self.account("Reed", "小號")

    def account(self, character, alias):
        data = dict(alias=alias, character=character, nonce=str(uuid4()))
        response = send(self.client, "/api/my-games", data)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), send(self.client, "/api/my-games", data).json())
        t = Tenant.objects.get(pk=response.json()["id"])
        self.save(t, character, "synthetic-pass")
        return t

    def save(self, t, key, password, expected="success"):
        self.launch(t, "credentials")
        with transaction.atomic():
            job, = dispatch._claim("worker", 0)
        with patch.object(Delivery, "receive", return_value=[key, password]), patch("django.db.connections.close_all"):
            pool_secret.save_credentials(job, self.cloud.stop)
        job.refresh_from_db()
        self.assertEqual(job.result, expected, job.detail)
        self.assertFalse(job.options)
        t.refresh_from_db()

    def launch(self, t, action="sync", count=1):
        t.refresh_from_db()
        extra = {"poolConsent": t.pool["grant"]} if action == "credentials" else {}
        body = launch_data(t, action, count=count, confirmed=True, **extra)
        response = send(self.client, url(t, "launch"), body)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["job"], send(self.client, url(t, "launch"), body).json()["job"])
        return Job.objects.get(pk=response.json()["job"])

    def claim(self):
        with transaction.atomic():
            dispatch.lock()
            job, = dispatch._claim("worker", 4, offer=self.cloud.offer())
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

    def test_play_update_only_once_after_confirmed_transfer(self):
        self.launch(self.t)
        job, rental = self.claim()
        rental.prepare()
        rental.update(transfer_sent=True)
        with self.assertRaises(InventoryError):
            rental.update(play_update_sent=True)
        rental.update(transfer_confirmed=True)
        rental.update(play_update_sent=True)
        with self.assertRaises(InventoryError):
            rental.update(play_update_sent=True)
        self.assertFalse(rental.lease.get("download_sent"))
        rental.update(download_sent=True)

    def test_consent_spending_and_opaque_slot(self):
        self.assertEqual(send(self.admin, "/api/admin/pool/capacity", {}).status_code, 404)
        self.assertEqual(send(self.client, url(self.t, "launch"), launch_data(self.t, "credentials")).status_code, 400)
        self.assertEqual(self.client.get("/api/admin/pool").status_code, 403)
        self.assertFalse(PoolSlot.objects.exists())
        self.assertFalse(self.cloud.submissions)
        self.link(self.t)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "synthetic-pass"])
        raw = PoolCredential.objects.get(tenant=self.t).sealed
        self.assertNotIn(b"synthetic-pass", bytes(raw))
        self.assertNotIn("synthetic-pass", str(self.client.get("/api/console").json()))
        self.assertNotIn(self.t.device, str(self.admin.get("/api/admin/pool").json()))
        self.t.pool["grant"] = "another"
        with self.assertRaises(Unrecognized):
            pool_secret.read(self.t)

    def test_reuse_and_switch_a_b_a(self):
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
        self.cloud.created = pad("replacement")
        nxt, second = self.claim()
        self.assertEqual(nxt.pk, task.pk)
        second.prepare()
        self.complete(nxt, second, 2)
        self.assertFalse(nxt.active)
        self.assertEqual((nxt.detail["count"], nxt.detail["done"]), (3, 3))
        self.assertEqual(nxt.result, "success")

    def test_wait_cancel_no_balance(self):
        task = self.launch(self.t)
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 1))
        task.refresh_from_db()
        self.assertEqual(task.detail["phase"], "waiting")
        self.assertTrue(dispatch.stop(task.pk, "stop"))
        self.assertFalse(Job.objects.get(pk=task.pk).active)
        self.assertFalse(self.cloud.submissions)

    def failed_binding(self, *, legacy=False):
        self.launch(self.t)
        job, rental = self.claim()
        rental.prepare()
        detail = dict(job.detail, phase="restore", result="incomplete", done=0, message="原機連線失敗。",
                      events=[dict(t=93, text="正在為已核對的 V08 建立專用 ADB 連線。")])
        jobs.persist(job, rental.runner, "end", detail, {"state": "unknown"}, self.t.profile)
        job.refresh_from_db()
        self.assertIn("原機連線失敗", job.detail["message"])
        self.t.refresh_from_db()
        slot = PoolSlot.objects.get()
        if legacy:
            slot.receipt.pop("retryFor")
            slot.save(update_fields=["receipt"])
        return slot

    def test_retry_original_restored_phone_from_previous_release_without_purchase(self):
        slot = self.failed_binding(legacy=True)
        self.assertTrue(self.client.get(url(self.t)).json()["recoverable"])
        body = launch_data(self.t, "run", count=1, confirmed=True, recover=True)
        reply = send(self.client, url(self.t, "launch"), body)
        self.assertEqual(reply.status_code, 200, reply.content)
        self.assertEqual(send(self.client, url(self.t, "launch"), body).json()["job"], reply.json()["job"])
        for action in ("link", "run"):
            job, rental = self.claim()
            self.assertEqual(job.action, action)
            self.assertEqual(job.options["sameSlot"], str(slot.pk))
            rental.runner.same_slot = job.options["sameSlot"]
            rental.prepare()
            self.assertFalse(rental.just_restored or job.options["rentVmos"])
            self.assertEqual(rental.t.device, slot.device)
            self.complete(job, rental)
        self.assertEqual((job.result, job.detail["done"]), ("success", 1))
        self.assertEqual([name for name, _ in self.cloud.submissions], ["createMoneyOrder", "clonePadBackup"])

    def test_retry_rejects_unconfirmed_transfer_or_different_user_or_expired_slot(self):
        slot = self.failed_binding()
        body = launch_data(self.t, "sync", confirmed=True, recover=True)
        self.assertTrue(self.client.get(url(self.t)).json()["recoverable"])
        self.assertEqual(send(self.admin, url(self.t,"launch"), body).status_code, 409)
        slot.receipt["transfer_sent"] = True
        slot.save(update_fields=["receipt"])
        self.assertFalse(self.client.get(url(self.t)).json()["recoverable"])
        self.assertEqual(send(self.client, url(self.t, "launch"), body).status_code, 409)
        slot.receipt.pop("transfer_sent")
        slot.expires = timezone.now()
        slot.save(update_fields=["receipt", "expires"])
        self.assertEqual(send(self.client, url(self.t, "launch"), body).status_code, 409)
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_recovery_never_falls_back_to_renting_when_original_disappears(self):
        self.failed_binding()
        body = launch_data(self.t, "sync", confirmed=True, recover=True)
        reply = send(self.client, url(self.t, "launch"), body)
        self.assertEqual(reply.status_code, 200)
        PoolSlot.objects.update(state="retired")
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 4, offer=self.cloud.offer()))
        self.assertEqual(len(self.cloud.submissions), 2)
        self.assertFalse(Job.objects.filter(active=True).exists())

    def test_only_pre_session_transport_may_retry(self):
        from contextlib import contextmanager
        from .vmos_runtime import handset

        self.launch(self.t)
        job, rental = self.claim()
        rental.prepare()
        attempts = []

        @contextmanager
        def connect(client, *args, **kwargs):
            attempts.append(client.pad)
            if len(attempts) == 1:
                client.connection_stage, client.adb_closed = "ADB 連線", True
                raise ConnectionError()
            yield "phone"

        with patch("scripts.vmos_android.connect", connect):
            with self.assertRaises(ConnectionError), handset(rental) as phone:
                self.assertEqual(phone, "phone")
                raise ConnectionError("game already entered")
        self.assertEqual(attempts, [self.cloud.pad, self.cloud.pad])
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_ambiguous_restore_fenced_and_interrupted_job_preserved(self):
        self.launch(self.t)
        job, rental = self.claim()
        self.cloud.lost_restore = True
        with self.assertRaises(InventoryError):
            rental.prepare()
        dispatch.fail_pool(job.pk, "worker")
        self.assertEqual(PoolSlot.objects.get().state, "quarantined")
        self.t.refresh_from_db()
        self.assertTrue(self.t.pool["paused"])
        self.assertTrue(PoolCredential.objects.filter(tenant=self.t).exists())
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_paused_run_keeps_the_reason_for_the_player(self):
        self.link(self.t)
        self.launch(self.t, "run")
        job, rental = self.claim()
        rental.prepare()
        rental.runner.pool_conflict = True
        reason = "未能辨認普通地下城選單，沒有出發。"
        detail = dict(job.detail, result="incomplete", done=0, phase="off", message=reason)
        jobs.persist(job, rental.runner, "end", detail, {"state": "leased"}, rental.t.profile)
        job.refresh_from_db()
        self.assertEqual(job.detail["phase"], "paused")
        self.assertIn(reason, job.detail["message"])

    def test_intervention_blocks_until_resume_and_revocation_forgets(self):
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
        self.assertFalse(PoolCredential.objects.filter(tenant=self.t).exists())
        self.assertFalse(self.t.pool["saved"])
        self.assertIsNone(PoolSlot.objects.get().tenant_id)

    def test_unclaimed_legacy_job_cannot_rent_without_new_consent(self):
        pending = self.launch(self.t)
        self.t.pool.pop("automatic")
        self.t.save(update_fields=["handover"])
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 4, offer=self.cloud.offer()))
        pending.refresh_from_db()
        self.assertEqual(pending.result, "stopped")
        self.assertFalse(PoolSlot.objects.exists())
        self.save(self.t, "Rowan", "synthetic-replacement")
        self.assertTrue(self.t.pool["automatic"])

    def test_automatic_daily_only_and_no_auto_renew(self):
        self.link(self.t)
        name, data = self.cloud.submissions[0]
        self.assertEqual((name, data["goodId"], data["autoRenew"]), ("createMoneyOrder", 13, False))

    def test_pause_active_role_stops_while_retaining_closed_slot(self):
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
        self.link(self.t)
        self.save(self.other, "Rowan", "other-password", "incomplete")
        self.assertEqual(pool_secret.read(self.other), ["Reed", "synthetic-pass"])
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

    def test_missing_jev_key_neither_rents_nor_quarantines_a_verified_slot(self):
        for linked in (False, True):
            if linked:
                self.link(self.t)
            task = self.launch(self.t, "run")
            self.assertEqual(task.action, "run" if linked else "link")
            before = list(PoolSlot.objects.values())
            with patch.dict(os.environ, DRAPO_COMPONENT="worker", DRAPO_JEV_TENANT=str(self.t.pk),
                            OPENROUTER_API_KEY=""), transaction.atomic():
                self.assertFalse(dispatch._claim("worker", 4, offer=self.cloud.offer()))
            task.refresh_from_db()
            self.assertFalse(task.active)
            self.assertEqual(task.result, "incomplete")
            self.assertIn("OpenRouter", task.detail["message"])
            self.assertEqual(list(PoolSlot.objects.values()), before)
            self.t.refresh_from_db()
            self.assertFalse(self.t.pool["paused"])

    def test_jev_preserves_requested_count_on_last_leg(self):
        self.link(self.t)
        task = self.launch(self.t, "run", 2)
        task.detail["done"] = 1
        task.save(update_fields=["detail"])
        with patch.dict(os.environ, DRAPO_COMPONENT="worker", DRAPO_JEV_TENANT=str(self.t.pk),
                        OPENROUTER_API_KEY=""):
            job, _ = self.claim()
            with patch("portal.cloud_vision.prepare"), patch("portal.dispatch.Thread"), patch("portal.jobs.Runner"):
                runner, _ = dispatch._launch(job)
            self.assertEqual(runner.requested_count, 2)

    def test_initial_run_verifies_first_and_preserves_nonce(self):
        original = self.launch(self.t, "run", 3)
        job, rental = self.claim()
        self.assertEqual(job.action, "link")
        rental.prepare()
        self.assertEqual(rental.receive(time.monotonic()+1, None, None), ["Rowan", "synthetic-pass"])
        self.complete(job, rental)
        self.assertTrue(job.active)
        self.assertEqual((job.pk, job.action, job.result), (original.pk, "run", "pending"))
        self.assertEqual((job.detail["count"], job.detail["done"]), (3, 0))
        nxt, run = self.claim()
        self.assertEqual((nxt.pk, nxt.action), (original.pk, "run"))
        run.prepare()
        self.assertFalse(run.just_restored)
        self.complete(nxt, run, 3)
        self.assertEqual(nxt.detail["done"], 3)
        self.assertEqual(len(self.cloud.submissions), 2)
        replay = launch_data(self.t, "run", count=3, confirmed=True, nonce=str(original.request_key))
        self.assertEqual(send(self.client, url(self.t, "launch"), replay).json()["job"], str(original.pk))

    def test_same_alias_two_players_no_data_leak_and_cross_owner_restore(self):
        from django.contrib.auth.models import User
        first = self.client
        device = self.link(self.t)
        self.client = type(first)()
        self.client.force_login(User.objects.create_user("friend"))
        other = self.account("Luna", "主號")
        for client, target in ((first, other), (self.client, self.t)):
            self.assertEqual(client.get(url(target)).status_code, 404)
            self.assertEqual(send(client, url(target, "pool"),
                                  dict(action="remove", revision=target.revision)).status_code, 404)
            self.assertEqual(send(client, url(target, "launch"),
                                  launch_data(target, "sync", confirmed=True)).status_code, 404)
        self.assertEqual(send(self.admin, url(other, "pool"),
                              dict(action="remove", revision=other.revision)).status_code, 403)
        self.assertEqual(self.link(other), device)
        self.assertEqual(pool_secret.read(other)[0], "Luna")
        self.client = first
        self.launch(self.t, "run")
        job, rental = self.claim()
        rental.prepare()
        self.assertTrue(rental.just_restored)
        self.assertEqual(rental.receive(time.monotonic()+1, None, None)[0], "Rowan")
        self.complete(job, rental)
        self.assertEqual([s for s, _ in self.cloud.submissions],
                         ["createMoneyOrder", "clonePadBackup", "clonePadBackup", "clonePadBackup"])

    def test_update_retains_identity_and_forces_clean_relink(self):
        device = self.link(self.t)
        prior = bytes(self.t.signature)
        self.save(self.t, "Rowan", "new-pass")
        self.assertEqual(bytes(self.t.signature), prior)
        self.assertEqual(pool_secret.read(self.t), ["Rowan", "new-pass"])
        self.assertIsNone(self.t.device)
        self.assertFalse(self.t.pool["bound"])
        self.assertEqual(self.link(self.t), device)
        self.assertEqual([s for s, _ in self.cloud.submissions],
                         ["createMoneyOrder", "clonePadBackup", "clonePadBackup"])
        self.save(self.t, "new-code", "newer-pass")
        self.launch(self.t, "run")
        job, rental = self.claim()
        rental.prepare()
        tag = rental.runner.new_identity
        rental.runner.new_identity = type(tag)(cv.imencode(".png", cv.flip(tag.label, 1))[1].tobytes())
        self.complete(job, rental)
        self.assertFalse(job.active)
        self.assertEqual(job.result, "incomplete")
        self.assertEqual(bytes(rental.t.signature), prior)
        self.assertTrue(rental.t.pool["paused"])
        self.assertFalse(Job.objects.filter(action="run", tenant=self.t).exists())

    def test_requote_no_funds_and_later_success_without_second_task(self):
        from .provision import SetupError
        task = self.launch(self.t, "run", 2)
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 4, offer=dict(self.cloud.offer(), available=False)))
        self.assertFalse(PoolSlot.objects.exists())
        job, rental = self.claim()
        with patch.object(self.cloud, "day_offer", return_value=DayOffer(13, 100, 0, True)):
            with self.assertRaises(SetupError):
                rental.prepare()
        jobs.persist(job, rental.runner, "end", dict(job.detail, result="incomplete"), {}, self.t.profile)
        self.assertFalse(self.cloud.submissions)
        self.assertFalse(PoolSlot.objects.exists())
        task.refresh_from_db()
        self.assertTrue(task.active)
        self.assertTrue(task.options["afterLink"])
        self.assertEqual(task.detail["phase"], "waiting")
        nxt, rental = self.claim()
        self.assertEqual(nxt.pk, task.pk)
        rental.prepare()
        self.complete(nxt, rental)
        self.assertEqual(nxt.action, "run")
        self.assertEqual(len(self.cloud.submissions), 2)

    def test_ambiguous_purchase_never_replayed(self):
        from .provision import SetupError
        self.launch(self.t)
        job, rental = self.claim()
        self.cloud.lost_order = True
        with self.assertRaises(SetupError):
            rental.prepare()
        dispatch.fail_pool(job.pk, "worker")
        with transaction.atomic():
            self.assertFalse(dispatch._claim("worker", 4, offer=self.cloud.offer()))
        self.assertEqual(len(self.cloud.submissions), 1)
        self.assertTrue(PoolSlot.objects.get().receipt.get("submitted"))
        self.assertEqual(PoolSlot.objects.get().state, "quarantined")

    def test_simultaneous_tasks_single_outstanding_order_per_dispatch(self):
        self.launch(self.t)
        self.launch(self.other)
        first, one = self.claim()
        self.assertEqual(PoolSlot.objects.count(), 1)
        one.prepare()
        self.cloud.created = pad("second-paid-child")
        second, two = self.claim()
        two.prepare()
        self.assertNotEqual(one.t.device, two.t.device)
        self.complete(first, one)
        self.complete(second, two)
        self.assertEqual(PoolSlot.objects.filter(state="idle").count(), 2)
        self.assertEqual([n for n, _ in self.cloud.submissions].count("createMoneyOrder"), 2)

    def test_delete_wipes_credential_and_role_releases_reusable_device(self):
        device = self.link(self.t)
        response = send(self.client, url(self.t, "pool"), dict(action="remove", revision=self.t.revision))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.get(url(self.t)).status_code, 404)
        self.assertEqual(self.admin.get(url(self.t)).status_code, 404)
        self.assertFalse(PoolCredential.objects.filter(tenant=self.t).exists())
        self.assertEqual(self.link(self.other), device)
        self.assertEqual(len(self.cloud.submissions), 3)

    def test_legacy_last_binder_only_can_opt_in_without_recycling_original(self):
        from .imports import occupied
        old = self.grant.tenant
        old.device, old.label, old.provider = "prior-device", "original", "vmos"
        old.signature = synthetic_identity().raw
        old.handover = {"vmos": {"imported": True, "expires": timezone.now().isoformat()}}
        old.save()
        Job.objects.create(tenant=old, actor=self.u, action="link", result="success", active=False)
        self.assertTrue(self.client.get(url(old)).json()["canAutomate"])
        params = dict(action="automate", revision=old.revision, confirmed=True)
        self.assertEqual(send(self.admin, url(old, "pool"), params).status_code, 403)
        self.assertEqual(send(self.client, url(old, "pool"), params).status_code, 200)
        old.refresh_from_db()
        self.assertIn("prior-device", occupied())
        self.assertFalse(PoolSlot.objects.exists())
        self.assertEqual(send(self.client, url(old, "pool"),
                              dict(action="revoke", revision=old.revision)).status_code, 200)
        old.refresh_from_db()
        self.assertFalse(old.pool)
        self.assertEqual(old.device, "prior-device")

    def test_reset_revokes_without_reassigning_owned_game(self):
        self.launch(self.t)
        answer = send(self.admin, "/api/admin/users", dict(id=self.u.pk, role="user",
                      active=True, reset=True, tenants=[]))
        self.assertEqual(answer.status_code, 200)
        self.assertFalse(PoolCredential.objects.filter(tenant__owner=self.u).exists())
        self.t.refresh_from_db()
        self.assertTrue(self.t.pool["paused"])
        self.assertFalse(self.t.pool["saved"])
        self.assertEqual(self.t.owner_id, self.u.pk)
        self.assertFalse(Job.objects.filter(active=True).exists())

    def test_dispatch_waits_for_quote_then_uses_worker_inventory(self):
        from threading import Event
        from .models import Dispatch

        task = self.launch(self.t)
        class Inline:
            def __init__(self, *, target, args, name):
                self.work = lambda: target(*args)
            def is_alive(self):
                return False
            def start(self):
                self.work()
            def join(self):
                pass

        ticks = []
        def tick(_):
            ticks.append(1)
            self.assertLess(len(ticks), 8)

        def fake_worker(job):
            self.assertEqual(job.pk, task.pk)
            self.assertTrue(job.options["rentVmos"])
            self.assertEqual(job.execution, "cloud")
            rental = Rental(job.tenant, SimpleNamespace(stop=self.cloud.stop, action=job.action,
                            execution=job.execution, job_id=job.pk, tenant=job.tenant, update=Mock(),
                            new_identity=synthetic_identity(), activities=None, quests={}, pool_closed=True),
                            self.cloud)
            rental.prepare()
            self.complete(job, rental)
            return None

        stop = Event()
        with patch.object(stop, "wait", side_effect=tick), patch("portal.dispatch.Thread", Inline), patch("portal.dispatch.close_old_connections"), \
                patch("portal.vmos_runtime.Client.worker", return_value=self.cloud), \
                patch("portal.dispatch._launch", side_effect=fake_worker), patch("django.db.connections.close_all"):
            dispatch.serve("cloud", stop, pause=0)
        self.assertEqual(Dispatch.objects.get().execution, "")
        self.assertEqual(Job.objects.get(pk=task.pk).result, "success")
        self.assertEqual(len(self.cloud.submissions), 2)
