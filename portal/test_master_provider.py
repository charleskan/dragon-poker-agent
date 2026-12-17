"""Exercise the master backup protocol without VMOS or a real phone."""
from hashlib import sha256
import os
from unittest.mock import Mock, call, patch

from django.test import SimpleTestCase

from .master_provider import MasterProvider, game_version, source_fingerprint
from .test_vmos_cloud import pad
from .vmos import InventoryError, device_key
from .vmos_runtime import Client


class MasterProviderTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="worker"))
        self.used = self.enterContext(patch("portal.imports.occupied", return_value=set()))
        self.stop = Mock()
        self.stop.is_set.return_value = self.stop.wait.return_value = False
        client = self.client_mock = Mock(spec=Client)
        client.imports = set()
        self.request = client._request
        self.provider = MasterProvider(client)
        self.source = pad("master")
        self.pin = source_fingerprint(self.source)

    def test_worker_only_and_no_new_general_client_permissions(self):
        with patch.dict(os.environ, DRAPO_COMPONENT="web"):
            with self.assertRaises(InventoryError):
                MasterProvider(self.client_mock)
            with self.assertRaises(InventoryError):
                self.provider.delete("old")
        with self.assertRaises(InventoryError):
            self.provider._post("createMoneyOrder", {})
        self.request.assert_not_called()
        with patch.object(Client, "_request") as post:
            for name in ("backupCalculate", "addBackup", "deleteUploadFiles"):
                with self.assertRaises(InventoryError):
                    Client("test", "test").post(name)
            post.assert_not_called()

    def test_pin_survives_renewal_and_matches_only_one_master(self):
        self.assertEqual(self.pin, sha256(b'["101","master","eq-master"]').hexdigest())
        renewed = dict(self.source, signExpirationTime=self.source["signExpirationTime"] + 86400000)
        self.request.return_value = [pad(), renewed]
        self.assertEqual(self.provider.source(self.pin), "master")
        self.used.assert_called_once_with()
        self.request.assert_called_once_with("userPadList", "POST", "{}")
        for other in (renewed, dict(renewed, equipmentId="another"), dict(renewed, padCode="another")):
            self.request.return_value = [renewed, other]
            with self.assertRaises(InventoryError):
                self.provider.source(self.pin)

    def test_installed_game_version_is_scoped_to_one_pad_and_one_ready_package(self):
        game = dict(packageName="jp.co.asobism.drapoker", versionName="7.23.5", versionCode=321, appState=0)
        phone = dict(padCode="master", apps=[dict(packageName="other"), game])
        self.request.return_value = [phone]
        self.assertEqual(game_version(self.client_mock, "master"), ("7.23.5", 321))
        self.request.assert_called_once_with("listInstalledApp", "POST", '{"padCodes":["master"]}')
        self.request.return_value = [dict(phone, apps=[dict(game, versionCode="321")])]
        self.assertEqual(game_version(self.client_mock, "master"), ("7.23.5", 321))
        for result in (None, [], [phone, phone], [dict(phone, padCode="other")],
                       [dict(phone, apps=[game, game])], [dict(phone, apps=[])]):
            self.request.return_value = result
            with self.subTest(result=result), self.assertRaises(InventoryError):
                game_version(self.client_mock, "master")
        for invalid in (dict(versionName="private"), dict(versionName=None), dict(versionCode=-1),
                        dict(versionCode=0), dict(versionCode=True), dict(versionCode="1.2.3"),
                        dict(versionCode=2 ** 31), dict(appState=1), dict(appState=False),
                        dict(packageName="jp.co.asobism.drapoker.demo")):
            self.request.return_value = [dict(phone, apps=[dict(game, **invalid)])]
            with self.subTest(invalid=invalid), self.assertRaises(InventoryError):
                game_version(self.client_mock, "master")
        self.request.reset_mock()
        with patch.dict(os.environ, DRAPO_COMPONENT="web"), self.assertRaises(InventoryError):
            game_version(self.client_mock, "master")
        self.request.assert_not_called()

    def test_invalid_or_assigned_sources_are_never_selected(self):
        for field, value in dict(userId=2, padCode="child", equipmentId="other", countryCode="JP",
                                 androidVersion="12", configName="V10", configId=2, status=2,
                                 shareStatus="shared", authorizeStatus="authorized", isTrialEquipment=True,
                                 monthTransferSwitch=True, signExpirationTime=1).items():
            self.request.return_value = [dict(self.source, **{field: value})]
            with self.subTest(field=field), self.assertRaises(InventoryError):
                self.provider.source(self.pin)
        self.request.return_value = [self.source]
        for collection in (self.client_mock.imports, self.used.return_value):
            collection.add(device_key(self.source))
            with self.assertRaises(InventoryError):
                self.provider.source(self.pin)
            collection.clear()

    def test_estimate_poll_then_one_create(self):
        self.request.side_effect = [
            dict(padCode="master", taskId="estimate"), dict(padCode="master", status="calculating"),
            dict(padCode="master", status="ready", totalSize=2048), dict(padCount=1, batchId="batch"),
        ]
        self.assertEqual(self.provider.calculate("master", self.stop), 2048)
        self.assertEqual(self.provider.create("master", "new"), "batch")
        self.assertEqual(self.request.call_args_list, [
            call("backupCalculate", "POST", '{"padCode":"master"}'),
            call("queryBackupCalculateResult", "POST", '{"padCode":"master"}'),
            call("queryBackupCalculateResult", "POST", '{"padCode":"master"}'),
            call("addBackup", "POST", '{"vcPadBackupList":[{"padCode":"master","name":"new"}]}'),
        ])

    def test_failed_calculation_or_cancel_does_not_resubmit(self):
        for status in (dict(status="failed"), dict(status="ready", totalSize=0), dict(status="calculating")):
            self.request.reset_mock()
            self.stop.wait.return_value = True
            self.request.side_effect = [dict(padCode="master", taskId="estimate"), dict(padCode="master", **status)]
            with self.assertRaises(InventoryError):
                self.provider.calculate("master", self.stop)
            self.assertEqual(self.request.call_count, 2)
        self.stop.is_set.return_value = True
        with self.assertRaises(InventoryError):
            self.provider.calculate("master", self.stop)
        with self.assertRaises(InventoryError):
            self.provider.verify("master", "new", "batch", self.stop)
        self.assertEqual(self.request.call_count, 2)

    def test_completed_batch_and_inventory_must_agree(self):
        item = dict(padCode="master", status=2, backupId="new-id")
        done = dict(batchId="batch", taskStatus=2, deviceCount=1, successCount=1, failCount=0, items=[item])
        entry = dict(name="new", backupId="new-id")
        self.request.side_effect = [
            dict(done, taskStatus=1, successCount=0, items=[dict(item, status=1, backupId=None)]),
            done, [entry], ["old-id", "new-id"],
        ]
        self.assertEqual(self.provider.verify("master", "new", "batch", self.stop), "new-id")
        self.assertEqual(self.request.call_args_list, [
            call("queryBackupBatch", "POST", '{"batchId":"batch"}'),
            call("queryBackupBatch", "POST", '{"batchId":"batch"}'),
            call("listPadBackups", "POST", '{"name":"new"}'),
            call("listPadBackupIds", "POST", "{}"),
        ])
        for bad in (dict(batchId="wrong"), dict(taskStatus=-1), dict(successCount=0), dict(failCount=1),
                    dict(items=[item, item]), dict(items=[dict(item, padCode="other")]),
                    dict(items=[dict(item, backupId=None)]), dict(items=[dict(item, status=4)])):
            self.request.side_effect = [dict(done, **bad)]
            with self.subTest(bad=bad), self.assertRaises(InventoryError):
                self.provider.verify("master", "new", "batch", self.stop)
        for entries, ids in (([entry, entry], ["new-id"]), ([dict(entry, backupId="other")], ["new-id"]),
                             ([entry], ["old-id"]), ([entry], ["new-id", "new-id"])):
            self.request.side_effect = [done, entries, ids]
            with self.assertRaises(InventoryError):
                self.provider.verify("master", "new", "batch", self.stop)

    def test_delete_exactly_one_and_fail_closed_without_replaying_writes(self):
        self.request.return_value = {"deletedCount": 1, "failed": []}
        self.provider.delete("old-id")
        self.request.assert_called_once_with("deleteUploadFiles", "POST", '["old-id"]')
        for reply in (dict(deletedCount=1, failed=[{}]), dict(deletedCount=0, failed=[]),
                      dict(deletedCount=True, failed=[]), InventoryError()):
            self.request.reset_mock()
            self.request.side_effect = [reply]
            with self.assertRaises(InventoryError):
                self.provider.delete("old-id")
            self.request.assert_called_once()
        for reply in (dict(padCount=2, batchId="batch"), dict(padCount=1), InventoryError()):
            self.request.reset_mock()
            self.request.side_effect = [reply]
            with self.assertRaises(InventoryError):
                self.provider.create("master", "new")
            self.request.assert_called_once()
