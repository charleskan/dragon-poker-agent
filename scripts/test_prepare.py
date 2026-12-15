import unittest
from unittest.mock import patch, Mock
from pathlib import Path
from tempfile import TemporaryDirectory
from scripts import prepare_phone as p


class InstallationTest(unittest.TestCase):
    def setUp(self):
        td=TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.parts = [Path(td.name)/name for name in p.HASHES]
        for part in self.parts:
            part.write_bytes(b'x')
        self.phone=Mock(path='/devices/trial')
        clock=patch('scripts.prepare_phone.time.sleep')
        clock.start()
        self.addCleanup(clock.stop)
        self.phone.call.side_effect=[{'enabled':False},{},{'adb':{'enabled':True,'allow_ips':['192.0.2.1']}},{}]

    @patch('scripts.prepare_phone.time.sleep')
    @patch('scripts.prepare_phone.transfer')
    def test_single_provider_reported_ip(self,transfer,sleep):
        transfer.side_effect=[p.SourceAddressMismatch('192.0.2.2'),None]
        p.install(self.phone,'192.0.2.1',self.parts)
        self.assertEqual(transfer.call_args.args[1],'192.0.2.2')
        self.assertEqual(transfer.call_count,2)

    @patch('scripts.prepare_phone.transfer')
    def test_reject_range(self,transfer):
        transfer.side_effect=p.SourceAddressMismatch('0.0.0.0/0')
        with self.assertRaises(ValueError):
            p.install(self.phone,'192.0.2.1',self.parts)
        self.assertEqual(transfer.call_count,1)

    def test_relay_not_replaced(self):
        self.phone.call.side_effect=[{'enabled':True}]
        with self.assertRaises(RuntimeError):
            with p.temporary_relay(self.phone,'192.0.2.1'):
                self.fail()
        self.assertEqual(self.phone.call.call_count,1)

    @patch('scripts.prepare_phone.upload')
    @patch('scripts.prepare_phone.android')
    def test_both_parts(self,android,upload):
        android.side_effect=['arm64-v8a','Success: created install session [57]',
                             'Success','Success','Success',
                             'package:/x/base.apk\npackage:/x/split_config.arm64_v8a.apk','','']
        p.install(self.phone,'192.0.2.1',self.parts)
        self.assertEqual(upload.call_count,2)
        self.assertEqual(android.call_args_list[4].args[1:],('pm','install-commit','57'))
        self.phone.call.assert_called_with('DELETE','/devices/trial/adb')

    @patch('scripts.prepare_phone.upload')
    @patch('scripts.prepare_phone.android')
    def test_abort(self,android,upload):
        android.side_effect=['arm64-v8a','Success: created install session [34]',
                             'Success',RuntimeError('bad split'),'Success','','']
        with self.assertRaisesRegex(RuntimeError,'bad split'):
            p.install(self.phone,'192.0.2.1',self.parts)
        self.assertEqual(android.call_args_list[4].args[1:],('pm','install-abandon','34'))
        self.phone.call.assert_called_with('DELETE','/devices/trial/adb')

    @patch('scripts.prepare_phone.android')
    def test_verify_hash_before_install(self,android):
        res=self.phone.http.put.return_value
        res.status_code=200
        res.json.return_value={'data':{'rc':0,'bytes':1}}
        android.return_value='unexpected'
        with self.assertRaisesRegex(RuntimeError,'integrity'):
            p.upload(self.phone,self.parts[0],'/data/local/tmp/trial.apk')

    @patch('scripts.prepare_phone.subprocess.run')
    def test_native_login_status(self,run):
        replies=['connected to test.invalid:27001','','','arm64-v8a,armeabi-v7a','Success','package:/x/base.apk\npackage:/x/split_config.arm64_v8a.apk','']
        run.side_effect=[Mock(stdout=msg,stderr='',returncode=0) for msg in replies]
        p.native_install(dict(host='test.invalid',port=27001,code='testonly'),self.parts)
        self.assertIn('install-multiple',run.call_args_list[4].args[0])

    @patch('scripts.prepare_phone.subprocess.run')
    def test_relay_offline(self,run):
        replies=['connected to test.invalid:27001','','error: device offline','']
        run.side_effect=[Mock(stdout=msg,stderr='',returncode=0) for msg in replies]
        with self.assertRaisesRegex(RuntimeError,'offline'):
            p.native_install(dict(host='test.invalid',port=27001,code='testonly'),self.parts)
        self.assertFalse(any('install-multiple' in c.args[0] for c in run.call_args_list))
