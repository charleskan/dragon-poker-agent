"""VMOS allocation across master rotations, using only the offline provider."""
from datetime import datetime
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.db import transaction
from django.test import TestCase, override_settings

from . import dispatch, lookup, pool, pool_secret
from .models import Job, MasterImage, PoolCredential, PoolSlot
from .pool_api import new_pool
from .provision import SetupError
from .test_vmos_cloud import DEVICES, Offline
from .tests import fixtures, send, synthetic_identity, url
from .vmos import InventoryError, device_key
from .vmos_runtime import Rental, expiry


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class MasterAllocationTests(TestCase):
    def setUp(self):
        fixtures(self)
        self.cloud = Offline()
        self.enterContext(patch.dict(os.environ, DRAPO_TRANSFER_LOOKUP_KEY="ab" * 32))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        self.old_offer = self.cloud.offer()
        self.cloud.backup = "rotated-offline-backup"
        self.offer = self.cloud.offer()
        self.master = MasterImage.objects.create(state="ready", current={
            "template": self.offer["template"], "generation": 2, "backup": self.cloud.backup,
        })

    def account(self, t, owner):
        t.owner = t.enrollee = owner
        t.provider = "vmos"
        t.handover = {"pool": dict(new_pool(owner), saved=True)}
        t.save()
        pool_secret.store(t, t.pk.hex, "password", lookup.for_code(t.pk.hex))

    def idle_slot(self, **version):
        self.account(self.t, self.u)
        self.cloud.rows.append(self.cloud.created)
        device = device_key(self.cloud.created)
        until = expiry(self.cloud.created)
        key = uuid4()
        lease = dict(order="dp" + key.hex, template=self.old_offer["template"], generation=1,
                     days=1, sku=self.offer["sku"], price=self.offer["price"], assigned=device,
                     expires=until, submitted=True, clone_sent=True, batch="original-batch",
                     restored=True, transfer_sent=True, transfer_confirmed=True, verified=True, **version)
        self.t.device, self.t.signature = device, synthetic_identity().raw
        self.t.pool["bound"] = True
        self.t.handover["vmos"] = lease
        self.t.save()
        return PoolSlot.objects.create(pk=key, sponsor=self.u, tenant=self.t, state="idle", device=device,
                                       expires=datetime.fromisoformat(until), days=1, sku=lease["sku"],
                                       price=lease["price"], template=lease["template"], receipt=lease)

    def queue(self, t, **extra):
        return Job.objects.create(tenant=t, actor=t.owner, action="sync" if t.pool["bound"] else "link",
                                  options=dict(pool=t.pool["grant"], revision=t.revision, **extra))

    def claim(self, offer=None):
        with transaction.atomic():
            dispatch.lock()
            return dispatch._claim("worker", 1, offer=offer)

    def publish(self):
        self.master.current.update(game_version="4.2.0", version_code=420, proof="worker-only")
        self.master.save(update_fields=["current"])

    def reuse(self, *, pinned=False, **version):
        slot = self.idle_slot(**version)
        self.queue(self.t, **({"sameSlot": str(slot.pk)} if pinned else {}))
        job, = self.claim(self.offer)
        runner = SimpleNamespace(stop=self.cloud.stop, job_id=job.pk, action=job.action, update=Mock(),
                                 execution=job.execution, tenant=job.tenant, vmos_transfer=False,
                                 same_slot=job.options.get("sameSlot"))
        rental = Rental(job.tenant, runner, self.cloud)
        rental.prepare()
        self.assertFalse(self.cloud.submissions)
        return slot, job, rental

    def test_old_install_refreshes_on_the_same_paid_order_after_probe_only(self):
        self.publish()
        slot, job, rental = self.reuse()
        prior, revision = slot.receipt, rental.t.revision
        self.assertEqual(rental.lease, prior)
        self.assertTrue(pool.refresh_after_probe(rental, 419))
        self.assertFalse(self.cloud.submissions)
        job.refresh_from_db()
        slot.refresh_from_db()
        self.assertEqual(slot.receipt, prior)
        self.assertEqual((slot.template, slot.job_id), (self.offer["template"], job.pk))
        self.assertEqual(job.options["revision"], revision + 1)
        self.assertTrue(job.options["vmosTransfer"] and rental.runner.vmos_transfer)
        self.assertFalse(job.options["rentVmos"])
        self.assertEqual((rental.lease["generation"], rental.lease["game_version"],
                          rental.lease["version_code"]), (2, "4.2.0", 420))
        self.assertNotIn("proof", rental.lease)
        self.assertNotIn("backup", rental.lease)
        for key in ("order", "submitted", "assigned", "expires", "days", "price", "sku"):
            self.assertEqual(rental.lease[key], prior[key])
        for key in ("clone_sent", "batch", "restored", "verified", "transfer_sent", "transfer_confirmed"):
            self.assertNotIn(key, rental.lease)
        rental.prepare()
        self.assertTrue(rental.just_restored)
        with self.assertRaises(pool.RecoveryRequired):
            pool.refresh_after_probe(rental, 419)
        rental.update(transfer_sent=True)
        rental.update(transfer_confirmed=True)
        rental.update(verified=True, installed_code=420)
        rental.runner.pool_closed = True
        with transaction.atomic():
            dispatch.lock()
            pool.finish(job, rental.t, rental.runner, dict(result="success"), {"state": "leased"})
        slot.refresh_from_db()
        self.assertEqual((slot.state, slot.tenant_id, slot.receipt), ("idle", self.t.pk, rental.lease))
        self.assertEqual([kind for kind, _ in self.cloud.submissions], ["clonePadBackup"])

    def test_legacy_release_unknown_equal_or_newer_install_never_triggers_restore(self):
        slot, job, rental = self.reuse()
        self.assertFalse(pool.refresh_after_probe(rental, 419))
        self.publish()
        for code in (None, True, 0, "419"):
            with self.assertRaises(pool.RecoveryRequired):
                pool.refresh_after_probe(rental, code)
        for code in (420, 421):
            self.assertFalse(pool.refresh_after_probe(rental, code))
        self.assertEqual(rental.lease, slot.receipt)
        self.assertFalse(self.cloud.submissions)

    def test_pinned_reuse_cannot_refresh_an_older_game(self):
        self.publish()
        slot, job, rental = self.reuse(pinned=True, version_code=419)
        self.assertFalse(job.options.get("upgrade"))
        with self.assertRaises(pool.RecoveryRequired):
            pool.refresh_after_probe(rental, 419)
        self.assertEqual(rental.lease, slot.receipt)
        self.assertFalse(self.cloud.submissions)

    def test_racing_changes_block_refresh_without_modifying_assignment(self):
        self.publish()
        slot, job, rental = self.reuse()
        for case, rows, change in (
            ("rotation", MasterImage.objects, dict(state="queued")),
            ("update", MasterImage.objects, dict(update_required=True)),
            ("stop", Job.objects, dict(stop="stop")),
            ("execution", Job.objects, dict(execution="other")),
            ("receipt", PoolSlot.objects, dict(receipt=dict(slot.receipt, transfer_confirmed=False))),
            ("grant", PoolCredential.objects, dict(grant="0" * 32)),
        ):
            with self.subTest(case=case), transaction.atomic():
                rows.update(**change)
                with self.assertRaises(pool.RecoveryRequired):
                    pool.refresh_after_probe(rental, 419)
                self.t.refresh_from_db()
                self.assertEqual(self.t.handover["vmos"], slot.receipt)
                self.assertEqual(rental.lease, slot.receipt)
                self.assertFalse(rental.runner.vmos_transfer)
                self.assertFalse(self.cloud.submissions)
                transaction.set_rollback(True)

    def test_unreadable_recovery_grant_prevents_eviction_or_replacement_purchase(self):
        self.publish()
        slot = self.idle_slot()
        self.account(self.other, self.owner)
        pending = self.queue(self.other)
        PoolCredential.objects.filter(tenant=self.t).update(grant="0" * 32)
        self.assertFalse(self.claim(self.offer))
        pending.refresh_from_db()
        self.assertEqual(pending.result, "incomplete")
        self.t.refresh_from_db()
        self.assertEqual(self.t.device, slot.device)
        self.assertEqual(self.t.handover["vmos"], slot.receipt)
        self.assertEqual(PoolSlot.objects.get().tenant_id, self.t.pk)
        self.assertFalse(self.cloud.submissions)

    def test_paused_role_is_not_reclaimed_or_allowed_to_block_another_eligible_slot(self):
        self.publish()
        held = self.idle_slot()
        self.t.pool["paused"] = True
        self.t.save(update_fields=["handover"])
        key = uuid4()
        receipt = dict(held.receipt, order="dp" + key.hex, assigned="other-paid-handset")
        available = PoolSlot.objects.create(pk=key, sponsor=self.u, state="idle", device=receipt["assigned"],
                                            expires=held.expires, days=held.days, sku=held.sku, price=held.price,
                                            template=held.template, receipt=receipt)
        self.account(self.other, self.owner)
        self.queue(self.other)
        job, = self.claim(self.offer)
        self.assertEqual(job.options["slot"], str(available.pk))
        self.assertFalse(job.options["rentVmos"])
        held.refresh_from_db()
        self.assertEqual((held.state, held.tenant_id), ("idle", self.t.pk))

    def test_ambiguous_original_receipt_stops_before_prepare(self):
        self.publish()
        slot = self.idle_slot()
        slot.receipt.pop("restored")
        slot.save(update_fields=["receipt"])
        self.t.handover["vmos"] = slot.receipt
        self.t.save(update_fields=["handover"])
        pending = self.queue(self.t)
        self.assertFalse(self.claim(self.offer))
        pending.refresh_from_db()
        self.assertEqual(pending.result, "incomplete")
        slot.refresh_from_db()
        self.assertEqual((slot.state, slot.tenant_id), ("idle", self.t.pk))
        self.assertFalse(self.cloud.submissions)

    def test_reuse_has_time_for_sync_but_not_a_full_restore(self):
        self.publish()
        for field in ("createTime", "signExpirationTime"):
            self.cloud.created[field] -= 84_600_000  # 30 minutes remain.
        slot, job, rental = self.reuse()
        with self.assertRaises(pool.RecoveryRequired):
            pool.refresh_after_probe(rental, 419)
        self.assertEqual(rental.lease, slot.receipt)
        self.assertFalse(self.cloud.submissions)

    def test_refresh_lost_ack_quarantines_without_repeating_order_or_clone(self):
        self.publish()
        slot, job, rental = self.reuse()
        self.assertTrue(pool.refresh_after_probe(rental, 419))
        self.cloud.lost_restore = True
        with self.assertRaises(InventoryError):
            rental.prepare()
        with self.assertRaises(SetupError):
            rental.prepare()
        dispatch.fail_pool(job.pk, job.execution)
        slot.refresh_from_db()
        self.assertEqual(slot.state, "quarantined")
        self.assertTrue(slot.receipt["clone_sent"])
        self.assertNotIn("restored", slot.receipt)
        self.assertEqual([kind for kind, _ in self.cloud.submissions], ["clonePadBackup"])

    def test_cross_account_reuse_restores_current_backup_without_balance(self):
        self.publish()
        slot = self.idle_slot()
        self.account(self.other, self.owner)
        self.queue(self.other)
        job, = self.claim(dict(self.old_offer, available=False, balance=0))
        self.assertTrue(job.options["vmosTransfer"])
        self.assertFalse(job.options["rentVmos"])
        self.t.refresh_from_db()
        self.assertIsNone(self.t.device)
        old_receipt = slot.receipt
        slot.refresh_from_db()
        self.assertEqual((slot.device, slot.tenant_id), (job.tenant.device, self.other.pk))
        self.assertEqual(slot.template, self.offer["template"])
        self.assertEqual(slot.receipt, old_receipt)
        runner = SimpleNamespace(stop=self.cloud.stop, job_id=job.pk, action=job.action, update=Mock())
        rental = Rental(job.tenant, runner, self.cloud)
        self.assertEqual((rental.lease["template"], rental.lease["generation"]), (slot.template, 2))
        self.assertEqual((rental.lease["game_version"], rental.lease["version_code"]), ("4.2.0", 420))
        self.assertNotIn(self.cloud.backup, str(rental.lease))
        self.assertNotIn("verified", rental.lease)
        rental.prepare()
        self.assertTrue(rental.just_restored)
        (operation, data), = self.cloud.submissions
        self.assertEqual(operation, "clonePadBackup")
        self.assertEqual(data["vcPadBackupList"], [{"backupId": self.cloud.backup}])

    def test_same_account_retains_verified_lease_and_receipt(self):
        self.publish()
        slot = self.idle_slot(game_version="4.2.0", version_code=420)
        prior = slot.receipt
        self.queue(self.t)
        job, = self.claim(self.offer)
        self.assertFalse(job.options["vmosTransfer"] or job.options["rentVmos"] or job.options.get("upgrade"))
        slot.refresh_from_db()
        self.assertEqual(slot.template, self.old_offer["template"])
        self.assertEqual(job.tenant.handover["vmos"], prior)
        self.assertEqual(slot.receipt, prior)

    def test_recovery_uses_original_batch_and_version_after_rotation(self):
        slot = self.idle_slot()
        self.t.pool.update(bound=False, paused=True)
        self.t.device = self.t.signature = None
        self.t.handover.pop("vmos")
        self.t.save()
        failed = Job.objects.create(tenant=self.t, actor=self.u, action="link", active=False,
                                    result="incomplete", detail={"done": 0})
        slot.receipt.pop("verified")
        slot.receipt["retryFor"] = dict(job=str(failed.pk), tenant=str(self.t.pk),
                                        actor=self.u.pk, grant=self.t.pool["grant"])
        slot.state, slot.tenant = "quarantined", None
        slot.save()
        failed.save(update_fields=["updated"])
        self.assertEqual(pool.retry_slot(self.t, self.u), slot)
        self.t.pool["paused"] = False
        self.t.save()
        self.queue(self.t, sameSlot=str(slot.pk))
        job, = self.claim(self.offer)
        self.assertFalse(job.options["rentVmos"])
        prior = dict(slot.receipt)
        slot.refresh_from_db()
        self.assertEqual(slot.receipt, prior)
        prior.pop("retryFor")
        self.assertEqual(job.tenant.handover["vmos"], prior)
        self.assertEqual(slot.template, self.old_offer["template"])

    def test_maintenance_blocks_reassignment_and_preserves_waiting_job(self):
        slot = self.idle_slot()
        self.account(self.other, self.owner)
        pending = self.queue(self.other)
        for state in ("queued", "running"):
            MasterImage.objects.update(state=state)
            self.assertFalse(self.claim(self.offer))
            pending.refresh_from_db()
            self.assertEqual((pending.result, pending.execution), ("pending", ""))
            slot.refresh_from_db()
            self.assertEqual((slot.state, slot.tenant_id, slot.template),
                             ("idle", self.t.pk, self.old_offer["template"]))
        MasterImage.objects.update(state="ready")
        job, = self.claim()
        self.assertEqual(job.pk, pending.pk)

    def test_stale_quote_cannot_start_order_but_fresh_quote_can(self):
        self.publish()
        self.account(self.t, self.u)
        pending = self.queue(self.t)
        self.assertFalse(self.claim(self.old_offer))
        self.assertFalse(PoolSlot.objects.exists())
        job, = self.claim(self.offer)
        self.assertEqual(job.pk, pending.pk)
        self.assertTrue(job.options["rentVmos"])
        lease = job.tenant.handover["vmos"]
        self.assertEqual((lease["template"], lease["generation"]), (self.offer["template"], 2))
        self.assertEqual((lease["game_version"], lease["version_code"]), ("4.2.0", 420))
        self.assertFalse(self.cloud.submissions)

    def test_submitted_order_from_before_first_rotation_is_not_rewritten_or_repeated(self):
        MasterImage.objects.update(current={})
        self.account(self.t, self.u)
        self.queue(self.t)
        job, = self.claim(self.old_offer)
        runner = SimpleNamespace(stop=self.cloud.stop, job_id=job.pk, action=job.action)
        rental = Rental(job.tenant, runner, self.cloud)
        rental.update(submitted=True)
        prior = dict(rental.lease)
        self.assertNotIn("generation", prior)
        MasterImage.objects.update(current=self.master.current)
        self.account(self.other, self.owner)
        self.queue(self.other)
        self.assertFalse(self.claim(self.offer))
        self.t.refresh_from_db()
        self.assertEqual(self.t.handover["vmos"], prior)
        slot = PoolSlot.objects.get()
        self.assertEqual((slot.job_id, slot.template), (job.pk, self.old_offer["template"]))

    def test_imported_receipt_is_never_reassigned_for_a_full_restore(self):
        slot = self.idle_slot()
        slot.receipt["imported"] = True
        slot.save(update_fields=["receipt"])
        self.account(self.other, self.owner)
        self.queue(self.other)
        self.assertFalse(self.claim())
        slot.refresh_from_db()
        self.assertEqual(slot.tenant_id, self.t.pk)
        self.assertEqual(slot.template, self.old_offer["template"])

    def test_direct_reservation_rechecks_maintenance_and_quote_inside_lock(self):
        data = dict(provider="vmos", owner=self.owner.pk, device="new", revision=self.t.revision)
        with patch("portal.dispatch.vmos_catalogue", return_value=self.cloud.catalogue()) as catalogue:
            for state in ("queued", "running"):
                MasterImage.objects.update(state=state)
                self.assertEqual(send(self.admin, url(self.t, "reserve"), data).status_code, 409)
            MasterImage.objects.update(state="ready")
            catalogue.return_value = dict(devices=[], offer=self.old_offer)
            self.assertEqual(send(self.admin, url(self.t, "reserve"), data).status_code, 409)
            self.t.refresh_from_db()
            self.assertFalse(self.t.handover)
            catalogue.return_value = self.cloud.catalogue()
            self.assertEqual(send(self.admin, url(self.t, "reserve"), data).status_code, 200)
        self.t.refresh_from_db()
        lease = self.t.handover["vmos"]
        self.assertEqual((lease["template"], lease["generation"]), (self.offer["template"], 2))
        self.assertNotIn(self.cloud.backup, str(lease))

    def test_direct_import_never_gets_a_master_template(self):
        with patch("portal.dispatch.vmos_catalogue", return_value=self.cloud.catalogue()):
            token = self.admin.get(DEVICES).json()["devices"][0]["id"]
            data = dict(provider="vmos", owner=self.owner.pk, device=token, revision=self.t.revision)
            MasterImage.objects.update(state="running")
            self.assertEqual(send(self.admin, url(self.t, "reserve"), data).status_code, 409)
            MasterImage.objects.update(state="ready")
            self.assertEqual(send(self.admin, url(self.t, "reserve"), data).status_code, 200)
        self.t.refresh_from_db()
        lease = self.t.handover["vmos"]
        self.assertEqual(set(lease), {"imported", "expires"})
        self.assertTrue(lease["imported"])
