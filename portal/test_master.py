import json
import os
from importlib import import_module
from threading import Event
from unittest.mock import Mock, call, patch

from django.apps import apps
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.test import TestCase, override_settings

from . import dispatch, master
from .master_provider import MasterProvider
from .models import Dispatch, MasterImage, Tenant
from .vmos import InventoryError
from .vmos_runtime import Client, fingerprint

MASTER = "synthetic-seed"
GAME = ("7.23.5", 321)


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
        self.new_id = "rotated-id"
        self.published_at_delete = []
        client = Client.worker()
        self.enterContext(patch.object(Client, "worker", return_value=client))
        self.enterContext(patch.object(client, "verify_backup", side_effect=self.lookup))
        self.game = self.enterContext(patch.object(master, "game_version", return_value=GAME))
        self.source = self.enterContext(patch.object(MasterProvider, "source", return_value="source-pad"))
        self.calculate = self.enterContext(patch.object(MasterProvider, "calculate", return_value=1024 ** 3))
        self.create = self.enterContext(patch.object(MasterProvider, "create", side_effect=self.submit))
        self.verify = self.enterContext(patch.object(MasterProvider, "verify", side_effect=self.complete))
        self.enterContext(patch.object(MasterProvider, "available", side_effect=lambda: list(self.remote.values())))
        self.delete = self.enterContext(patch.object(MasterProvider, "delete", side_effect=self.drop))

    def tearDown(self):
        self.http.assert_not_called()

    def lookup(self, name=None, *, backup_id=None):
        if backup_id is not None and backup_id in self.remote.values():
            return backup_id
        if name not in self.remote:
            raise InventoryError("Unknown backup")
        return self.remote[name]

    def submit(self, pad, name):
        self.batch = (pad, name, "batch-one")
        return self.batch[2]

    def complete(self, pad, name, batch, stop):
        if stop.is_set() or (pad, name, batch) != self.batch:
            raise InventoryError("Wrong batch")
        self.remote[name] = self.new_id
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
        self.restart()

    def publish_again(self, game=("7.24.0", 322), key="second-id"):
        self.assertEqual(self.image.state, "ready")
        self.new_id = key
        self.game.return_value = game
        self.restart()

    def restart(self):
        self.execution += "-resume"
        Dispatch.objects.update(execution=self.execution)
        self.image.state, self.image.execution, self.image.step = "running", self.execution, "verify"
        self.image.revision += 1
        self.image.save()
        self.rotate()

    def assert_active(self, generation, name, backup_id):
        active = master.active_image()
        self.assertEqual((active["generation"], active.get("name"), active["template"]),
                         (generation, name if generation else None, fingerprint(backup_id)))

    def test_seed_and_successful_rotation_keep_only_active_backup(self):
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
        self.assertEqual(self.game.call_count, 3)
        self.assertEqual((self.image.current["game_version"], self.image.current["version_code"]), GAME)
        self.assertFalse(self.image.previous or self.image.pending or self.image.cleanup)
        self.delete.assert_called_once_with("seed-id")
        self.assertEqual(self.remote, {name: "rotated-id", "unrelated": "other-id"})
        self.publish_again()
        self.assert_active(2, self.batch[1], "second-id")
        self.publish_again(("7.25.0", 323), "third-id")
        self.assert_active(3, self.batch[1], "third-id")
        self.assertEqual(self.delete.call_args_list, [call("seed-id"), call("rotated-id"), call("second-id")])
        self.assertEqual(self.published_at_delete, list(map(fingerprint, ["rotated-id", "second-id", "third-id"])))
        self.assertEqual(set(self.remote.values()), {"third-id", "other-id"})
        self.assertFalse(self.image.pending or self.image.cleanup or self.image.previous)

    def existing_pair(self):
        self.rotate()
        self.remote[MASTER] = "seed-id"
        self.image.previous = master._seal("image", master._current({}))
        self.image.save()
        self.delete.reset_mock()

    def test_source_probe_is_read_only(self):
        with patch("builtins.print"):
            master.check_source()
        self.source.assert_called_once_with(self.pin)
        self.calculate.assert_not_called()
        self.create.assert_not_called()
        self.delete.assert_not_called()
        self.assertFalse(self.image.pending or self.image.previous)

    def test_downgrade_and_blocked_build_stop_before_backup(self):
        self.rotate()
        self.publish_again(("7.22.0", 320))
        self.assertEqual((self.image.state, self.image.step), ("failed", "outdated"))
        self.image.update_required, self.image.blocked_version = True, GAME[1]
        self.game.return_value = GAME
        self.restart()
        self.assertEqual((self.image.state, self.image.step), ("failed", "outdated"))
        self.assertTrue(self.image.update_required)
        self.assertEqual(self.image.blocked_version, GAME[1])
        self.assertFalse(self.image.previous)
        self.calculate.assert_called_once()
        self.create.assert_called_once()
        self.delete.assert_called_once_with("seed-id")

    def test_only_verified_newer_image_reopens_gate_and_retires_prior_release(self):
        self.rotate()
        prior = self.image.current
        self.image.update_required, self.image.blocked_version = True, GAME[1]
        self.verify.side_effect = InventoryError("not ready")
        self.publish_again()
        self.assertEqual((self.image.state, self.image.step), ("review", "backup"))
        self.assertTrue(self.image.update_required)
        self.assertEqual(self.image.current, prior)
        self.assertFalse(self.image.previous)
        self.verify.side_effect = self.complete
        self.resume()
        self.assertEqual(self.image.state, "ready")
        self.assertFalse(self.image.update_required)
        self.assertIsNone(self.image.blocked_version)
        self.assertFalse(self.image.previous)
        self.assertNotIn("rotated-id", self.remote.values())
        self.assertEqual(self.image.current["version_code"], 322)

    def test_gate_rechecked_atomically_if_blocked_build_changes_during_verification(self):
        def block(*args):
            MasterImage.objects.update(update_required=True, blocked_version=GAME[1])
            return self.complete(*args)

        self.verify.side_effect = block
        self.rotate()
        self.assertEqual((self.image.state, self.image.step), ("review", "changed_version"))
        self.assertTrue(self.image.update_required)
        self.assert_active(0, MASTER, "seed-id")
        self.delete.assert_not_called()

    def test_missing_install_and_changed_build_during_calculation_abort_before_submit(self):
        self.game.side_effect = InventoryError("missing package")
        self.rotate()
        self.assertEqual((self.image.state, self.image.step), ("failed", "version"))
        self.calculate.assert_not_called()
        self.game.side_effect = [GAME, ("7.24.0", 322)]
        self.restart()
        self.assertEqual((self.image.state, self.image.step), ("failed", "version"))
        self.calculate.assert_called_once()
        self.create.assert_not_called()
        self.delete.assert_not_called()

    def test_changed_build_during_backup_never_publishes(self):
        self.game.side_effect = [GAME, GAME, ("7.24.0", 322)]
        self.rotate()
        self.assertEqual((self.image.state, self.image.step), ("review", "changed_version"))
        self.assert_active(0, MASTER, "seed-id")
        self.assertEqual(master._check("pending", self.image.pending)["version_code"], GAME[1])
        self.delete.assert_not_called()

    def test_unsigned_version_change_invalidates_the_image(self):
        self.rotate()
        MasterImage.objects.update(current=dict(self.image.current, version_code=999))
        with self.assertRaises(InventoryError):
            master.active_image()

    def test_legacy_receipt_cannot_be_published_as_a_verified_release(self):
        self.verify.side_effect = InventoryError("not ready")
        self.rotate()
        pending = master._check("pending", self.image.pending)
        del pending["version_code"], pending["game_version"]
        self.image.pending = master._seal("pending", pending)
        self.resume()
        self.assertEqual((self.image.state, self.image.step), ("review", "changed_version"))
        self.verify.assert_called_once()
        self.create.assert_called_once()
        self.assert_active(0, MASTER, "seed-id")
        self.delete.assert_not_called()

    def test_legacy_cleanup_preserves_previous_or_reconciles_lost_ack(self):
        migrate = import_module("portal.migrations.0013_master_ota").preserve_legacy_cleanup
        self.existing_pair()
        previous = master._seal("image", dict(master._current({}), name=MASTER))
        current = master._current(self.image.current)
        del current["game_version"], current["version_code"]
        for state in ("queued", "running", "cleanup_pending"):
            if state == "cleanup_pending":
                del self.remote[MASTER]
            MasterImage.objects.update(current=master._seal("image", current), previous=previous, state=state)
            migrate(apps, Mock(connection=connection))
            self.image.refresh_from_db()
            self.assertEqual(self.image.cleanup, {"legacy": True})
            self.restart()
            self.assertEqual((self.image.state, self.image.cleanup), ("ready", {}))
            self.assertEqual(self.image.previous, previous if MASTER in self.remote else {})
            self.assert_active(1, self.batch[1], "rotated-id")
        self.delete.assert_not_called()
        self.create.assert_called_once()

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

    def test_missing_new_image_blocks_old_backup_deletion_until_reverified(self):
        self.delete.side_effect = InventoryError("temporarily unavailable")
        self.rotate()
        self.assertEqual(self.image.state, "cleanup_pending")
        name = self.batch[1]
        active = self.remote.pop(name)
        self.delete.side_effect = self.drop
        self.resume()
        self.assertEqual(self.image.state, "cleanup_pending")
        self.assertEqual(self.remote[MASTER], "seed-id")
        self.delete.assert_called_once_with("seed-id")
        self.remote[name] = active
        self.resume()
        self.assertEqual(self.image.state, "ready")
        self.assertEqual(self.remote, {name: active, "unrelated": "other-id"})
        self.create.assert_called_once()

    def test_second_cleanup_retry_does_not_repeat_first_deletion(self):
        self.existing_pair()

        def drop_first(key):
            if key == "rotated-id":
                raise InventoryError("temporarily unavailable")
            self.drop(key)

        self.delete.side_effect = drop_first
        self.publish_again()
        self.assertEqual(self.image.state, "cleanup_pending")
        self.assertFalse(self.image.previous)
        self.assertEqual(self.image.cleanup["template"], fingerprint("rotated-id"))
        self.assertNotIn("seed-id", self.remote.values())
        self.delete.side_effect = self.drop
        self.resume()
        self.assertEqual(self.image.state, "ready")
        self.assertEqual(self.delete.call_args_list, [call("seed-id"), call("rotated-id"), call("rotated-id")])
        self.assertEqual(set(self.remote.values()), {"second-id", "other-id"})

    def test_cleanup_retry_does_not_rotate_or_delete_the_active_backup(self):
        self.existing_pair()
        self.delete.side_effect = InventoryError("delete unavailable")
        self.publish_again()
        self.assertEqual(self.image.state, "cleanup_pending")
        self.assert_active(2, self.batch[1], "second-id")
        self.assertEqual(self.image.previous["template"], fingerprint("rotated-id"))
        self.assertEqual(self.image.cleanup["template"], fingerprint("seed-id"))
        self.delete.side_effect = self.drop
        self.resume()
        self.assertEqual(self.image.state, "ready")
        self.assertEqual(self.create.call_count, 2)
        self.assertEqual(self.delete.call_args_list, [call("seed-id")] * 2 + [call("rotated-id")])
        self.assertNotIn("seed-id", self.remote.values())
        self.assertEqual(self.remote["unrelated"], "other-id")
        self.assert_active(2, self.batch[1], "second-id")
        self.assertNotIn("rotated-id", self.remote.values())

    def test_lost_delete_ack_is_reconciled_without_repeating_delete(self):
        def lost_ack(backup_id):
            self.drop(backup_id)
            raise InventoryError("response lost")

        self.existing_pair()
        self.delete.side_effect = lost_ack
        self.publish_again()
        self.assertEqual(self.image.state, "cleanup_pending")
        self.delete.side_effect = self.drop
        self.resume()
        self.assertEqual(self.image.state, "ready")
        self.assertEqual(self.delete.call_args_list, [call("seed-id"), call("rotated-id")])
        self.assertEqual(self.create.call_count, 2)
        self.assert_active(2, self.batch[1], "second-id")

    def test_tampering_cannot_redirect_active_image_to_another_real_backup(self):
        self.rotate()
        self.assertEqual(self.image.state, "ready")
        self.image.current.update(name="unrelated", template=fingerprint("other-id"))
        self.image.save(update_fields=["current"])
        with self.assertRaises(InventoryError):
            master.active_image()

    def test_tampered_cleanup_target_cannot_delete_an_unrelated_backup(self):
        self.existing_pair()
        self.delete.side_effect = InventoryError("temporary failure")
        self.publish_again()
        self.assertEqual(self.image.state, "cleanup_pending")
        self.image.cleanup.update(name="unrelated", template=fingerprint("other-id"))
        self.delete.side_effect = self.drop
        self.resume()
        self.delete.assert_called_once_with("seed-id")
        self.assertEqual(self.remote["unrelated"], "other-id")
        self.assert_active(2, self.batch[1], "second-id")
