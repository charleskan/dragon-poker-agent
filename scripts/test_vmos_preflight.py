"""No credentials, external calls or real phone images."""
import os
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2
import numpy as np

from portal import cloud
from portal.vmos import Inventory, InventoryError
from scripts.vmos_preflight import check, load_keys


class VMOSTest(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"DRAPO_COMPONENT": "worker"})
        env.start()
        self.addCleanup(env.stop)
        self.inventory = Inventory("test", "YOUR_SECRET_ACCESS_KEY")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.frame = Path(tmp.name) / "frame.png"
        cv2.imwrite(str(self.frame), np.zeros((1280, 720, 3), dtype=np.uint8))
        self.plan = dict(id=13, goodTime=1440, goodPrice=100, currentPrice=110,
                         equipmentNumber=1, chargeType=1)
        self.model = dict(configName="V08", countryList=[dict(armCountryCode="HK", sellOutFlag=False)],
                          goodTimes=[dict(self.plan, goodTime=43200), self.plan])
        self.answers = {
            "listPadBackups": [{"name": "master", "backupId": "private-id"}],
            "listPadBackupIds": ["private-id"],
            "getCloudGoodList": {"configs": [self.model]},
            "getAccountBalance": {"accountBalance": 8},
        }

    def report(self):
        with patch.object(self.inventory, "_query", side_effect=self.answers.__getitem__):
            return check(self.frame, self.inventory, "master")

    def test_live_read_only(self):
        with patch("portal.vmos.requests.request") as request:
            def respond(method, url, **kwargs):
                name = url.split("?")[0].split("/")[-1]
                return Mock(status_code=200, json=lambda: {"code": 200, "data": self.answers[name]})
            request.side_effect = respond
            report = check(self.frame, self.inventory, "master")
            self.assertEqual(request.call_count, 4)
            for call in request.call_args_list:
                self.assertFalse(call.kwargs["allow_redirects"])
                self.assertTrue(call.args[1].startswith("https://api.vmoscloud.com/vcpcloud/api/padApi/"))
            self.assertEqual(report["shortfall_us_cents"], 92)
            self.assertEqual(report["blockers"], ["unsupported_adb_geometry", "insufficient_balance"])
            self.assertNotIn("private-id", str(report))

    @patch("portal.vmos.time.time", return_value=1747555200)
    @patch("portal.vmos.requests.request")
    def test_get_signature_and_redirect(self, request, clock):
        request.return_value.status_code = 302
        with self.assertRaises(InventoryError):
            self.inventory.day_offer()
        self.assertEqual(request.call_args.kwargs["headers"]["X-Sign"],
                         "9519840fb09259a04a2f87766df6693ce170cc95479b011f6e49696c44a37953")
        self.assertTrue(request.call_args.args[1].endswith("?androidVersion=13"))
        self.assertIsNone(request.call_args.kwargs["data"])
        with self.assertRaises(KeyError):
            self.inventory._query("createMoneyOrder")
        request.assert_called_once()

    def test_backup_required_and_unambiguous(self):
        self.answers["listPadBackupIds"] = []
        with self.assertRaises(InventoryError):
            self.report()
        self.answers["listPadBackupIds"] = ["private-id"]
        self.answers["listPadBackups"] *= 2
        with self.assertRaises(InventoryError):
            self.report()

    def test_daily_stock_and_geometry(self):
        cv2.imwrite(str(self.frame), np.zeros((1600, 720, 3), dtype=np.uint8))
        self.answers["getAccountBalance"]["accountBalance"] = 100
        self.assertEqual(self.report()["blockers"], [])
        self.model["countryList"][0]["sellOutFlag"] = True
        self.assertEqual(self.report()["blockers"], ["sold_out"])
        self.plan["chargeType"] = 2
        with self.assertRaises(InventoryError):
            self.report()

    def test_offline_does_not_use_network(self):
        with patch("portal.vmos.requests.request") as request:
            self.assertEqual(check(self.frame)["blockers"], ["unsupported_adb_geometry"])
            request.assert_not_called()

    def test_credentials_not_for_web(self):
        with patch.dict(os.environ, {"DRAPO_COMPONENT": "web", "VMOS_SECRET_KEY": "test"}):
            with self.assertRaises(InventoryError):
                Inventory("a", "b")
            with self.assertRaisesRegex(RuntimeError, "Mixed credential scopes"):
                cloud.main()

    def test_key_file(self):
        keyfile = self.frame.parent / "test.env"
        keyfile.write_text("VMOS_ACCESS_KEY=a\nVMOS_SECRET_KEY=b=c\n")
        with patch.dict(os.environ, {"DRAPO_COMPONENT": ""}):
            keyfile.chmod(0o644)
            with self.assertRaises(InventoryError):
                load_keys(keyfile)
            keyfile.chmod(0o600)
            self.assertEqual(load_keys(keyfile), ("a", "b=c"))
