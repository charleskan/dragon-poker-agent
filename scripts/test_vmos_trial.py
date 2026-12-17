"""Offline transaction and tunnel tests with no VMOS account or keys."""
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import Mock, patch

from portal.vmos import DayOffer, InventoryError
from scripts import vmos_trial as module
from scripts.vmos_android import tunnel_args


class TrialTest(TestCase):
    def setUp(self):
        d = TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state = Path(d.name)
        (self.state/"v08pad").write_text("source")
        (self.state/"v08finalbatch").write_text("batch")
        for target, value in (("ORDER","test-order"),("STATE",self.state),("time", Mock(time=time.time))):
            cm = patch.object(module,target,value)
            cm.start()
            self.addCleanup(cm.stop)
        self.trial = module.Trial("test","offline")
        self.trial.day_offer = Mock(return_value=DayOffer(13,100,100,True))
        self.trial.verify_backup = Mock(return_value="pinned")
        self.existing = [dict(padCode="source",equipmentId=1),dict(padCode="old",equipmentId=2)]
        self.child = dict(padCode="new",equipmentId=3,configId=4,configName="V08",
                          androidVersion="13",countryCode="HK",monthTransferSwitch=False,
                          signExpirationTime=int((time.time()+86400)*1000),status=1)
        self.allocated = False
        self.order = dict(equipmentList=[dict(equipmentId=3,padCode="new")],
                          orders=[dict(payPrice=100,goodNum=1,orderStatus=1)])
        self.timeout = False
        self.trial.lookup = Mock(return_value=self.order)
        self.trial.post = Mock(side_effect=self.post)

    def post(self,name,**body):
        if name=="queryBackupBatch":
            pad = "source" if body["batchId"]=="batch" else "new"
            return dict(batchId=body["batchId"], taskStatus=2, successCount=1, failCount=0, deviceCount=1,
                        items=[dict(status=2, padCode=pad, backupId="pinned")])
        if name=="userPadList":
            return self.existing + ([self.child] if self.allocated else [])
        if name=="createMoneyOrder":
            self.assertFalse(self.allocated)
            self.assertEqual(body,dict(customOrderNo=module.ORDER,goodId=13,goodNum=1,
                                       androidVersionName="Android13",countryCode="HK",autoRenew=False))
            self.allocated = True
            if self.timeout:
                raise InventoryError
            return self.order
        if name=="padDetails":
            self.assertEqual(body["padCodes"],["new"])
            return dict(pageData=[dict(padCode="new",padStatus=10,online=1)])
        if name=="clonePadBackup":
            self.assertEqual(body,dict(vcPadBackupList=[dict(backupId="pinned")],
                                       pads=[dict(padCode="new")]))
            return dict(batchId="clone")
        self.fail("unexpected operation")

    def test_recover_by_lookup_and_no_second_order(self):
        self.timeout = True
        self.trial.provision(Mock())
        self.trial.lookup.assert_called_once()
        self.assertEqual(self.trial.verify_backup.call_count, 2)
        self.trial.verify_backup.assert_called_with(backup_id="pinned")
        self.assertEqual((self.state/"clone.batch").read_text(),"clone")
        with self.assertRaises(InventoryError):
            self.trial.provision(Mock())

    def test_no_substitute_on_stock_price_balance_or_missing_backup(self):
        for bad in [DayOffer(13,101,1000,True),DayOffer(13,100,8,True),
                    DayOffer(13,100,100,False),DayOffer(7,100,100,True)]:
            self.trial.day_offer.return_value = bad
            with self.assertRaises(InventoryError):
                self.trial.provision(Mock())
        self.trial.verify_backup.return_value="wrong"
        with self.assertRaises(InventoryError):
            self.trial.provision(Mock())
        self.assertFalse(self.allocated)

    def test_old_pad_will_not_be_overwritten(self):
        self.child["padCode"]="old"
        self.order["equipmentList"][0]["padCode"]="old"
        with self.assertRaises(InventoryError):
            self.trial.provision(Mock())
        self.assertFalse((self.state/"clone.batch").exists())

    def test_no_renewal(self):
        self.child["monthTransferSwitch"]=True
        with self.assertRaises(InventoryError):
            self.trial.provision(Mock())
        self.assertFalse((self.state/"clone.batch").exists())

    def test_bound_tunnel(self):
        cmd = "ssh -oHostKeyAlgorithms=+ssh-rsa user_1@8.8.8.8 -p 1824 -L 8572:adb-proxy:53728 -Nf"
        info = dict(enable=True,padCode="new",command=cmd,key="offline-test")
        args, key = tunnel_args(info,"new")
        self.assertNotIn(key, args)
        self.assertIn("127.0.0.1:18572:adb-proxy:53728", args)
        for bad in [dict(command=cmd+" -t"),dict(padCode="old"),dict(enable=False),
                    dict(command=cmd.replace("8.8.8.8","127.0.0.1"))]:
            with self.assertRaises(InventoryError):
                tunnel_args(dict(info,**bad),"new")

    def test_ssh_provider_variant(self):
        cmd = "ssh -oHostKeyAlgorithms=ssh-rsa user_1@8.8.8.8 -p 1824 -L 8572:localhost:53728 -Nf"
        info = dict(enable=True,padCode="new",command=cmd,key="offline-test")
        args, _ = tunnel_args(info,"new")
        self.assertIn("127.0.0.1:18572:localhost:53728",args)
        self.assertNotIn("-oHostKeyAlgorithms=ssh-rsa",args)

    def test_resume_cannot_order_or_restore(self):
        from scripts.vmos_resume import Existing
        client = Existing("offline","test")
        for method in ("createMoneyOrder","clonePadBackup"):
            with self.assertRaises(InventoryError):
                client.post(method)

    @patch("scripts.vmos_clipboard.time.sleep")
    def test_clipboard_is_cleared(self, sleep):
        from scripts.vmos_clipboard import Paste
        import struct
        channel = Mock()
        channel.recv.side_effect = [bytes([1]),struct.pack(">Q",1),struct.pack(">BQ",1,2)]
        Paste(channel)("mock")
        frames = [call.args[0] for call in channel.sendall.call_args_list]
        self.assertEqual(frames,[struct.pack(">BQ?I",9,1,True,4)+b"mock",
                                 struct.pack(">BQ?I",9,2,False,0)])

    def test_clipboard_clear_on_missing_ack(self):
        from scripts.vmos_clipboard import Paste
        import struct
        channel = Mock()
        channel.recv.side_effect = [b"",struct.pack(">BQ",1,2)]
        with self.assertRaises(InventoryError):
            Paste(channel)("mock")
        self.assertEqual(channel.sendall.call_args.args[0],struct.pack(">BQ?I",9,2,False,0))
