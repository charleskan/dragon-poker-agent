"""Only the currently verified VMOS image may be quoted or cloned."""
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from django.test import SimpleTestCase

from .provision import SetupError
from .vmos import DayOffer, InventoryError
from .vmos_runtime import Client, Rental, fingerprint


class MasterRuntime(SimpleTestCase):
    def setUp(self):
        self.imported = "vmos-" + "a" * 64
        config = dict(access="test", secret="synthetic", imports=[self.imported], backup="seed-id")
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="worker", VMOS_CREDENTIALS=json.dumps(config)))
        self.enterContext(patch.object(Client, "_request", side_effect=AssertionError("unexpected VMOS request")))
        self.image = dict(generation=2, name="rotated", template=fingerprint("new-id"))
        self.active = Mock(return_value=self.image)
        self.enterContext(patch.dict(sys.modules, {"portal.master": SimpleNamespace(active_image=self.active)}))
        self.client = Client.worker()
        self.client.verify_backup = Mock(return_value="new-id")
        self.client.day_offer = Mock(return_value=DayOffer(13, 100, 500, True))
        self.client.ready, self.client.post, self.client.resolve = Mock(), Mock(), Mock()
        self.client.pad = "child-pad"
        self.lease = dict(assigned="child", template=self.image["template"], submitted=True)
        tenant = SimpleNamespace(handover={"vmos": self.lease}, device="child", pool={}, vmos_setup="assigned")
        runner = SimpleNamespace(update=Mock(), stop=Mock(wait=lambda _: False))
        self.rental = Rental(tenant, runner, self.client)
        self.rental.update = Mock(side_effect=self.lease.update)
        self.complete = dict(taskStatus=2, successCount=1, failCount=0,
                             items=[dict(status=2, padCode=self.client.pad, backupId="new-id")])

    def test_worker_reads_each_current_pin_lazily_without_changing_seed(self):
        self.active.assert_not_called()
        self.assertEqual(self.client.imports, {self.imported})
        seed = dict(generation=0, template=fingerprint("seed-id"))
        self.active.side_effect = [seed, self.image]
        self.client.verify_backup.side_effect = ["seed-id", "new-id"]
        self.assertEqual(self.client.offer()["template"], seed["template"])
        offer = self.client.offer()
        self.assertEqual(offer["template"], self.image["template"])
        self.assertEqual(self.client.verify_backup.call_args_list, [call(backup_id="seed-id"), call("rotated")])
        self.assertEqual(self.client.backup, "seed-id")
        for private in ("new-id", "seed-id", "rotated"):
            self.assertNotIn(private, str(offer))

    def test_restore_rechecks_quote_and_clones_only_the_verified_raw_key(self):
        self.assertEqual(self.client.offer()["template"], self.lease["template"])
        self.client.post.side_effect = [{"batchId": "batch"}, self.complete]
        self.rental.restore()
        self.assertEqual(self.active.call_count, 2)
        self.assertEqual(self.client.verify_backup.call_args_list, [call("rotated"), call("rotated")])
        self.assertEqual(self.client.post.call_args_list, [
            call("clonePadBackup", vcPadBackupList=[{"backupId": "new-id"}], pads=[{"padCode": "child-pad"}]),
            call("queryBackupBatch", batchId="batch"),
        ])
        self.assertTrue(self.lease["restored"])
        self.assertNotIn("new-id", str(self.lease))
        self.assertEqual(self.client.backup, "seed-id")

    def test_bad_or_unavailable_pin_never_falls_back_to_seed(self):
        for image in (None, {}, dict(self.image, template="invalid")):
            with self.subTest(image=image):
                self.active.return_value = image
                with self.assertRaises(InventoryError):
                    self.client.offer()
        self.active.side_effect = InventoryError("unverified")
        with self.assertRaises(InventoryError):
            self.rental.restore()
        self.client.verify_backup.assert_not_called()
        self.client.day_offer.assert_not_called()
        self.client.post.assert_not_called()
        self.rental.update.assert_not_called()

    def test_name_resolving_to_the_seed_after_rotation_blocks_quote_and_clone(self):
        self.client.verify_backup.return_value = "seed-id"
        with self.assertRaises(InventoryError):
            self.client.offer()
        with self.assertRaises(InventoryError):
            self.rental.restore()
        self.client.day_offer.assert_not_called()
        self.client.post.assert_not_called()
        self.rental.update.assert_not_called()

    def test_cutover_after_quote_blocks_stale_purchase_and_restore(self):
        self.lease["template"] = self.client.offer()["template"]
        self.active.return_value = dict(generation=3, name="next", template=fingerprint("next-id"))
        self.client.verify_backup.return_value = "next-id"
        with self.assertRaises(SetupError):
            self.rental.buy()
        with self.assertRaises(InventoryError):
            self.rental.restore()
        self.client.post.assert_not_called()
        self.rental.update.assert_not_called()

    def test_submitted_batch_and_already_restored_phone_need_no_active_lookup(self):
        self.lease.update(clone_sent=True, batch="old-batch")
        self.client.post.return_value = self.complete
        self.rental.restore()
        self.rental.prepare()
        self.client.post.assert_called_once_with("queryBackupBatch", batchId="old-batch")
        self.client.resolve.assert_called_once_with("child", self.lease)
        self.active.assert_not_called()
        self.client.verify_backup.assert_not_called()
        self.client.ready.assert_not_called()

    def test_direct_client_keeps_its_explicit_pin_without_worker_lookup(self):
        direct = Client("test", "synthetic")
        direct.backup = "fixture-id"
        direct.verify_backup = Mock(return_value=direct.backup)
        direct.day_offer = self.client.day_offer
        self.assertEqual(direct.offer()["template"], fingerprint(direct.backup))
        direct.verify_backup.assert_called_once_with(backup_id=direct.backup)
        self.active.assert_not_called()
