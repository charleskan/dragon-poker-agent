"""Offline owner provisioning checks. No provider or Secret Manager access."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import call, patch

from infra import vmos_owner as owner
from portal.master_provider import source_fingerprint
from portal.vmos import InventoryError, device_key


class MasterSourceTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="", GITHUB_ACTIONS=""))
        self.proof = Path(self.enterContext(TemporaryDirectory()))
        (self.proof / "v08pad").write_text("master\n")
        (self.proof / "v08finalbatch").write_text("batch")
        self.row = dict(userId=101, padCode="master", equipmentId="eq-master", createTime=100,
                        signExpirationTime=200, countryCode="HK", androidVersion="13", configId=4,
                        configName="V08")
        self.item = dict(status=2, padCode="master", backupId="seed")
        self.task = dict(batchId="batch", taskStatus=2, successCount=1, failCount=0,
                         deviceCount=1, items=[self.item])
        self.data = dict(listPadBackups=[dict(name="Seed Label", backupId="seed")],
                         listPadBackupIds=["seed"], queryBackupBatch=self.task,
                         userPadList=[self.row, dict(padCode="child", equipmentId="eq-child")])
        self.request = self.enterContext(patch.object(
            owner.Handoff, "_request", side_effect=lambda name, method, payload: self.data[name]))
        self.cloud = self.enterContext(patch.object(owner, "cloud"))
        self.config = dict(access="test", secret="offline", backup="seed", poolKey="keep",
                           imports=["vmos-" + "a" * 64], extension={"other": "unchanged"})

    def test_only_adds_pin_and_reads_verified_inventory(self):
        updated = owner.with_master_source(self.config, self.proof)
        self.assertNotIn("masterSource", self.config)
        self.assertEqual(updated, dict(self.config, masterSource=source_fingerprint(self.row)))
        self.assertEqual(self.request.call_args_list, [
            call("queryBackupBatch", "POST", '{"batchId":"batch"}'),
            call("listPadBackups", "POST", "{}"), call("listPadBackupIds", "POST", "{}"),
            call("userPadList", "POST", "{}"),
        ])
        self.data["listPadBackups"][0]["name"] = "Renamed Seed"
        self.row["signExpirationTime"] += 100
        self.assertEqual(owner.with_master_source(updated, self.proof), updated)
        self.cloud.assert_not_called()

    def test_rejects_changed_backup_pin_and_imported_source(self):
        for bad in (dict(backup="other"), dict(masterSource="0" * 64),
                    dict(imports=[device_key(self.row)])):
            with self.subTest(bad=bad), self.assertRaises(InventoryError):
                owner.with_master_source(dict(self.config, **bad), self.proof)
        self.cloud.assert_not_called()

    def test_batch_must_bind_exactly_one_successful_original_backup(self):
        for bad in (dict(batchId="other"), dict(taskStatus=1), dict(successCount=True), dict(failCount=1),
                    dict(deviceCount=2), dict(items=[self.item, self.item]),
                    dict(items=[dict(self.item, backupId="other")]), dict(items=[dict(self.item, status=0)]),
                    dict(items=[dict(self.item, padCode="child")]), dict(items=[dict(self.item, equipmentId=9)])):
            self.data["queryBackupBatch"] = dict(self.task, **bad)
            with self.subTest(bad=bad), self.assertRaises(InventoryError):
                owner.with_master_source(self.config, self.proof)

    def test_missing_or_ambiguous_master(self):
        for rows in ([], [self.row, self.row], [self.row, dict(self.row, padCode="child")],
                     [dict(self.row, countryCode="JP")]):
            self.data["userPadList"] = rows
            with self.subTest(rows=rows), self.assertRaises(InventoryError):
                owner.with_master_source(self.config, self.proof)

    def test_receipt_requires_unique_cloneable_backup_id(self):
        entry = self.data["listPadBackups"][0]
        for entries, ids in (([], ["seed"]), ([entry], []), ([entry], ["seed", "seed"]),
                             ([entry, dict(entry, name="other")], ["seed"]),
                             ([entry, dict(entry, backupId="other")], ["seed", "other"]),
                             ([dict(entry, backupId="other")], ["other"])):
            self.data.update(listPadBackups=entries, listPadBackupIds=ids)
            with self.subTest(entries=entries, ids=ids), self.assertRaises(InventoryError):
                owner.with_master_source(self.config, self.proof)

    def test_bad_receipt_stops_before_network(self):
        path = self.proof / "v08finalbatch"
        path.write_text("x\ny")
        with self.assertRaises(InventoryError):
            owner.with_master_source(self.config, self.proof)
        path.unlink()
        path.symlink_to("v08pad")
        with self.assertRaises(OSError):
            owner.with_master_source(self.config, self.proof)
        self.request.assert_not_called()

    def test_provisioning_is_opt_in_and_refuses_rotation(self):
        with patch.object(owner, "load_keys", return_value=("test", "offline")):
            with self.assertRaises(InventoryError):
                owner.payload(None)
            with self.assertRaises(InventoryError):
                owner.payload(None, proof=self.proof, bootstrap_name="Seed Label")
            base = json.loads(owner.payload(None, bootstrap_name="Seed Label"))
            self.assertNotIn("masterSource", base)
            self.assertEqual(json.loads(owner.payload(None, proof=self.proof)),
                             dict(base, masterSource=source_fingerprint(self.row)))
            self.cloud.side_effect = [b"481892049079", owner.NAME.encode(), b"1"]
            with self.assertRaises(InventoryError):
                owner.install(None, proof=self.proof)
            self.assertEqual(self.cloud.call_count, 3)
            self.assertTrue(all("data" not in c.kwargs for c in self.cloud.call_args_list))
