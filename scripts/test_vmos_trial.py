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


class ScrcpyChannelTest(TestCase):
    def setUp(self):
        from scripts import vmos_clipboard as channel

        self.channel = channel
        self.phone = Mock(bin="adb")
        self.phone.name = "phone"
        self.phone.cmd.side_effect = [b"", b"4321\n", b""]
        self.enterContext(patch.object(Path, "read_bytes", return_value=b"server"))
        self.enterContext(patch.object(channel, "DIGEST", channel.sha256(b"server").hexdigest()))
        self.enterContext(patch.object(channel.time, "sleep"))
        self.launch = self.enterContext(patch.object(channel.subprocess, "Popen"))
        self.proc = self.launch.return_value
        self.proc.poll.return_value = None
        self.proc.returncode = 0
        self.proc.wait.return_value = 0
        self.remove = self.enterContext(patch.object(channel.subprocess, "run"))
        self.connect = self.enterContext(patch.object(channel.socket, "create_connection"))
        self.sock = self.connect.return_value.__enter__.return_value
        self.sock.recv.return_value = b"\x00"

    def test_video_only_reads_dummy_and_keeps_frame_headers(self):
        with self.channel.video_channel(self.phone) as stream:
            self.assertIs(stream, self.sock)
            self.sock.recv.assert_called_once_with(1)
            self.assertEqual(self.connect.call_args.args[0], ("127.0.0.1", 4321))
            args = self.launch.call_args.args[0]
            self.assertTrue({"video=true", "audio=false", "control=false", "video_codec=h264", "max_fps=20",
                             "video_bit_rate=5000000", "send_codec_meta=true", "send_frame_meta=true",
                             "power_on=false", "clipboard_autosync=false", "send_device_meta=false",
                             "tunnel_forward=true", "send_dummy_byte=true", "cleanup=false"}.issubset(args))
            self.assertFalse(any(arg.startswith("max_size=") for arg in args))
        self.phone.check_game.assert_called_once_with()
        self.sock.sendall.assert_not_called()
        self.proc.wait.assert_called_once_with(timeout=3)
        self.assertEqual(self.remove.call_args.args[0][-3:], ["forward", "--remove", "tcp:4321"])
        self.assertIs(self.remove.call_args.kwargs["check"], True)
        self.phone.cmd.assert_called_with("shell", "rm", "-f", self.phone.cmd.call_args_list[0].args[-1])

    def test_nonzero_video_exit_fails_after_cleanup(self):
        self.proc.returncode = self.proc.wait.return_value = 1
        with self.assertRaises(self.channel.VideoClosedError), self.channel.video_channel(self.phone):
            pass
        self.remove.assert_called_once()
        self.assertEqual(self.phone.cmd.call_args.args[:3], ("shell", "rm", "-f"))

    def test_start_failure_is_clean_only_when_every_cleanup_succeeds(self):
        self.connect.side_effect = ConnectionRefusedError
        with self.assertRaises(self.channel.VideoClosedError), self.channel.video_channel(self.phone):
            self.fail()
        self.proc.wait.assert_called_once_with(timeout=3)
        self.remove.assert_called_once()
        self.assertEqual(self.phone.cmd.call_args.args[:3], ("shell", "rm", "-f"))
        self.phone.cmd.side_effect = [b"", b"4321\n", OSError("jar")]
        with self.assertRaisesRegex(OSError, "jar"), self.channel.video_channel(self.phone):
            self.fail()

    def test_terminated_video_does_not_claim_clean_exit(self):
        self.proc.wait.side_effect = [self.channel.subprocess.TimeoutExpired("adb", 3), -15]
        with self.assertRaises(self.channel.subprocess.TimeoutExpired), self.channel.video_channel(self.phone):
            pass
        self.proc.terminate.assert_called_once_with()
        self.remove.assert_called_once()

    def test_cleanup_after_failed_process_and_forward_removal(self):
        timeout = self.channel.subprocess.TimeoutExpired("adb", 3)
        self.proc.wait.side_effect = [timeout, timeout, -9]
        self.remove.side_effect = OSError("forward")
        with self.assertRaisesRegex(OSError, "forward"), self.channel.video_channel(self.phone):
            raise ValueError("decoder")
        self.proc.terminate.assert_called_once_with()
        self.proc.kill.assert_called_once_with()
        self.assertEqual(self.proc.wait.call_count, 3)
        self.assertEqual(self.phone.cmd.call_args.args[:3], ("shell", "rm", "-f"))

    def test_video_fails_closed_and_clipboard_stays_control_only(self):
        with patch.object(self.channel, "DIGEST", "invalid"):
            with self.assertRaises(self.channel.VideoClosedError), self.channel.video_channel(self.phone):
                self.fail()
            with self.assertRaises(InventoryError), self.channel.clipboard(self.phone):
                self.fail()
        with patch.object(self.phone, "check_game", side_effect=RuntimeError):
            with self.assertRaises(self.channel.VideoClosedError), self.channel.video_channel(self.phone):
                self.fail()
        self.phone.cmd.assert_not_called()
        with self.channel.clipboard(self.phone) as paste:
            self.assertIsInstance(paste, self.channel.Paste)
            self.assertTrue({"video=false", "audio=false", "control=true"}.issubset(self.launch.call_args.args[0]))

    def test_video_push_failure_requires_cleanup_and_forward_must_be_known(self):
        self.phone.cmd.side_effect = [OSError("push"), b""]
        with self.assertRaises(self.channel.VideoClosedError), self.channel.video_channel(self.phone):
            self.fail()
        self.assertEqual(self.phone.cmd.call_args.args[:3], ("shell", "rm", "-f"))
        self.phone.cmd.side_effect = [OSError("push"), OSError("jar")]
        with self.assertRaisesRegex(OSError, "jar"), self.channel.video_channel(self.phone):
            self.fail()
        self.phone.cmd.side_effect = [b"", b"", b""]
        with self.assertRaises(InventoryError), self.channel.video_channel(self.phone):
            self.fail()
        self.launch.assert_not_called()
