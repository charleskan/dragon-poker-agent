"""Offline rotation tests. Only the worker's provider boundary is simulated."""
import json
import os
from threading import Event
from unittest.mock import call, patch

from django.contrib.auth.models import User
from django.db import transaction
from django.test import TestCase, override_settings

from . import dispatch, master
from .master_provider import MasterProvider
from .models import Dispatch, MasterImage, Tenant
from .vmos import InventoryError
from .vmos_runtime import Client, MASTER, fingerprint


@override_settings(COMPONENT="worker", CLOUD=True, LOCAL=False)
class MasterRotationTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("operator", password=None)
        self.execution = "rotation-worker"
        self.stop = Event()
        Dispatch.objects.create(pk=1, execution=self.execution)
        self.image = MasterImage.objects.create(pk=1, state="running", step="verify",
                                                actor=self.admin, execution=self.execution)
        self.pin = "a" * 64
        config = dict(access="synthetic", secret="offline-key-" * 4, masterSource=self.pin,
                      backup="seed-id", imports=[])
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="worker", VMOS_CREDENTIALS=json.dumps(config)))
        self.http = self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        self.remote = {MASTER: "seed-id", "unrelated": "other-id"}
        self.published_at_delete = []
        client = Client.worker()
        self.enterContext(patch.object(Client, "worker", return_value=client))
        self.enterContext(patch.object(client, "verify_backup", side_effect=self.lookup))
        self.source = self.enterContext(patch.object(MasterProvider, "source", return_value="source-pad"))
        self.calculate = self.enterContext(patch.object(MasterProvider, "calculate", return_value=1024 ** 3))
        self.create = self.enterContext(patch.object(MasterProvider, "create", side_effect=self.submit))
        self.verify = self.enterContext(patch.object(MasterProvider, "verify", side_effect=self.complete))
        self.enterContext(patch.object(MasterProvider, "available", side_effect=lambda: list(self.remote.values())))
        self.delete = self.enterContext(patch.object(MasterProvider, "delete", side_effect=self.drop))

    def tearDown(self):
        self.http.assert_not_called()

    def lookup(self, name):
        if name not in self.remote:
            raise InventoryError("Unknown backup")
        return self.remote[name]

    def submit(self, pad, name):
        self.batch = (pad, name, "batch-one")
        return self.batch[2]

    def complete(self, pad, name, batch, stop):
        if stop.is_set() or (pad, name, batch) != self.batch:
            raise InventoryError("Wrong batch")
        self.remote[name] = "rotated-id"
        return self.remote[name]

    def drop(self, backup_id):
        self.published_at_delete.append(master.active_image()["template"])
        name, = [name for name, key in self.remote.items() if key == backup_id]
        del self.remote[name]

    def rotate(self):
        master.run(self.execution, self.stop)
        self.image.refresh_from_db()

    def resume(self):
        self.assertIn(self.image.state, ("review", "cleanup_pending"))
        self.execution += "-resume"
        Dispatch.objects.update(execution=self.execution)
        self.image.state, self.image.execution, self.image.step = "running", self.execution, "verify"
        self.image.revision += 1
        self.image.save()
        self.rotate()

    def assert_active(self, generation, name, backup_id):
        active = master.active_image()
        self.assertEqual((active["generation"], active["name"], active["template"]),
                         (generation, name, fingerprint(backup_id)))

    def test_seed_and_successful_rotation_publish_before_deleting_only_previous_backup(self):
        self.assert_active(0, MASTER, "seed-id")
        self.rotate()
        self.assertEqual(self.image.state, "ready")
        self.source.assert_called_with(self.pin)
        self.calculate.assert_called_once_with("source-pad", self.stop)
        self.create.assert_called_once()
        pad, name = self.create.call_args.args
        self.assertEqual(pad, "source-pad")
        self.assertNotEqual(name, MASTER)
        self.verify.assert_called_once_with(pad, name, "batch-one", self.stop)
        self.assert_active(1, name, "rotated-id")
        self.delete.assert_called_once_with("seed-id")
        self.assertEqual(self.published_at_delete, [fingerprint("rotated-id")])
        self.assertEqual(self.remote, {name: "rotated-id", "unrelated": "other-id"})
        self.assertFalse(self.image.pending or self.image.previous)

    def test_source_probe_is_read_only(self):
        with patch("builtins.print"):
            master.check_source()
        self.source.assert_called_once_with(self.pin)
        self.calculate.assert_not_called()
        self.create.assert_not_called()
        self.delete.assert_not_called()
        self.assertFalse(self.image.pending or self.image.previous)

    def test_source_failure_leaves_the_seed_untouched(self):
        self.source.side_effect = InventoryError("private provider response")
        self.rotate()
        self.assertEqual(self.image.state, "failed")
        self.calculate.assert_not_called()
        self.create.assert_not_called()
        self.delete.assert_not_called()
        self.assert_active(0, MASTER, "seed-id")

    def test_outstanding_paid_restore_blocks_rotation_before_creation(self):
        Tenant.objects.create(name="reserved", provider="vmos", handover={
            "vmos": {"template": fingerprint("seed-id"), "submitted": True, "clone_sent": True},
        })
        self.rotate()
        self.assertEqual((self.image.state, self.image.step), ("failed", "blocked"))
        self.create.assert_not_called()
        self.delete.assert_not_called()
        self.assert_active(0, MASTER, "seed-id")

    def test_ambiguous_creation_never_submits_a_second_backup(self):
        self.create.side_effect = InventoryError("response lost")
        self.rotate()
        self.assertEqual(self.image.state, "review")
        self.assertTrue(self.image.pending)
        self.resume()
        self.assertEqual(self.image.state, "review")
        self.create.assert_called_once()
        self.delete.assert_not_called()
        self.assert_active(0, MASTER, "seed-id")

    def test_verify_retry_reuses_exact_batch_without_resubmission(self):
        self.verify.side_effect = InventoryError("incomplete batch")
        self.rotate()
        self.assertEqual(self.image.state, "review")
        self.delete.assert_not_called()
        self.assert_active(0, MASTER, "seed-id")
        self.verify.side_effect = self.complete
        self.resume()
        self.assertEqual(self.image.state, "ready")
        self.create.assert_called_once()
        self.assertEqual(self.verify.call_args_list, [call(*self.batch, self.stop)] * 2)
        self.assert_active(1, self.batch[1], "rotated-id")
        self.delete.assert_called_once_with("seed-id")

    def test_stop_during_create_preserves_receipt_for_verify_only_retry(self):
        def stop_after_submit(pad, name):
            batch = self.submit(pad, name)
            self.stop.set()
            return batch

        self.create.side_effect = stop_after_submit
        self.rotate()
        self.assertEqual(self.image.state, "review")
        self.verify.assert_not_called()
        self.delete.assert_not_called()
        self.stop = Event()
        self.resume()
        self.assertEqual(self.image.state, "ready")
        self.create.assert_called_once()
        self.verify.assert_called_once_with(*self.batch, self.stop)
        self.assert_active(1, self.batch[1], "rotated-id")

    def test_tampered_batch_receipt_never_reaches_the_provider(self):
        self.verify.side_effect = InventoryError("batch not ready")
        self.rotate()
        self.assertEqual(self.image.state, "review")
        self.image.pending["batch"] = "forged-batch"
        self.resume()
        self.assertEqual(self.image.state, "review")
        self.create.assert_called_once()
        self.verify.assert_called_once()
        self.delete.assert_not_called()
        self.assert_active(0, MASTER, "seed-id")

    def test_stale_execution_cannot_interrupt_active_worker(self):
        with transaction.atomic():
            dispatch.lock()
            master.interrupted("stale-worker")
            self.image.refresh_from_db()
            self.assertEqual((self.image.state, self.image.execution), ("running", self.execution))
            master.interrupted(self.execution)
        self.image.refresh_from_db()
        self.assertEqual(self.image.state, "failed")
        self.rotate()
        self.create.assert_not_called()
        self.delete.assert_not_called()
        self.assert_active(0, MASTER, "seed-id")

    def test_admin_demotion_after_calculation_blocks_creation(self):
        def revoke(*_):
            User.objects.filter(pk=self.admin.pk).update(is_superuser=False)
            return 1024 ** 3

        self.calculate.side_effect = revoke
        self.rotate()
        self.calculate.assert_called_once()
        self.create.assert_not_called()
        self.delete.assert_not_called()
        self.assert_active(0, MASTER, "seed-id")

    def test_cleanup_retry_does_not_rotate_or_delete_the_active_backup(self):
        self.delete.side_effect = InventoryError("delete unavailable")
        self.rotate()
        self.assertEqual(self.image.state, "cleanup_pending")
        self.assert_active(1, self.batch[1], "rotated-id")
        self.assertTrue(self.image.previous)
        self.delete.side_effect = self.drop
        self.resume()
        self.assertEqual(self.image.state, "ready")
        self.create.assert_called_once()
        self.assertEqual(self.delete.call_args_list, [call("seed-id")] * 2)
        self.assertNotIn("seed-id", self.remote.values())
        self.assertEqual(self.remote["unrelated"], "other-id")
        self.assert_active(1, self.batch[1], "rotated-id")

    def test_lost_delete_ack_is_reconciled_without_repeating_delete(self):
        def lost_ack(backup_id):
            self.drop(backup_id)
            raise InventoryError("response lost")

        self.delete.side_effect = lost_ack
        self.rotate()
        self.assertEqual(self.image.state, "cleanup_pending")
        self.resume()
        self.assertEqual(self.image.state, "ready")
        self.delete.assert_called_once_with("seed-id")
        self.create.assert_called_once()
        self.assert_active(1, self.batch[1], "rotated-id")

    def test_tampering_cannot_redirect_active_image_to_another_real_backup(self):
        self.rotate()
        self.assertEqual(self.image.state, "ready")
        self.image.current.update(name="unrelated", template=fingerprint("other-id"))
        self.image.save(update_fields=["current"])
        with self.assertRaises(InventoryError):
            master.active_image()

    def test_tampered_cleanup_target_cannot_delete_an_unrelated_backup(self):
        self.delete.side_effect = InventoryError("temporary failure")
        self.rotate()
        self.assertEqual(self.image.state, "cleanup_pending")
        self.image.previous.update(name="unrelated", template=fingerprint("other-id"))
        self.delete.side_effect = self.drop
        self.resume()
        self.delete.assert_called_once_with("seed-id")
        self.assertEqual(self.remote["unrelated"], "other-id")
        self.assert_active(1, self.batch[1], "rotated-id")
