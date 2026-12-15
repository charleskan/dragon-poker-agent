"""Local smoke tests for the time-limited interactive session. These do not use the network."""
from unittest.mock import patch, Mock
from contextlib import nullcontext
import unittest
from scripts import play_session as p


class TestPhone(unittest.TestCase):
    @patch('scripts.play_session.Path.read_text',return_value='{"name":"fake"}')
    @patch('scripts.play_session.api_key',return_value='test')
    @patch('scripts.play_session.Clousd')
    @patch('builtins.input',return_value='cancel')
    def test_cancel(self,prompt,cloud,*rest):
        c=cloud.return_value
        c.call.side_effect=[{'device':dict(name='fake',label='Dragon Poker - PvE 01',state='stopped')},
                            {'balance_cents':996,'balance':'test'}]
        p.main()
        c.lease.assert_not_called()
        c.act.assert_not_called()

    @patch('scripts.play_session.Path.read_text',return_value='{"name":"fake"}')
    @patch('scripts.play_session.api_key',return_value='test')
    @patch('scripts.play_session.Clousd')
    @patch('builtins.input',return_value='')
    @patch('scripts.play_session.select.select',return_value=([0],[],[]))
    @patch('scripts.play_session.webbrowser.open')
    @patch("scripts.play_session.sys.stdin.readline",return_value="\n")
    def test_operator_session(self,readline,browse,wait,prompt,cloud,*rest):
        c=cloud.return_value
        c.call.side_effect=[{'device':dict(name='fake',label='Dragon Poker - PvE 01',state='stopped')},
                            {'balance_cents':996,'balance':'test'},dict(packages=[p.PACKAGE]),{'balance':'test'}]
        c.lease.return_value=nullcontext()
        p.main()
        c.lease.assert_called_once_with(True)
        c.act.assert_called_once_with(dict(op='open_app',package=p.PACKAGE))
        wait.assert_called_once()
        self.assertLessEqual(wait.call_args.args[3],600)
        c.observe.assert_not_called()

    @patch('scripts.play_session.Path.read_text',return_value='{"name":"fake"}')
    @patch('scripts.play_session.api_key',return_value='test')
    @patch('scripts.play_session.Clousd')
    @patch('builtins.input',return_value='')
    @patch('scripts.play_session.select.select',return_value=([0],[],[]))
    @patch('scripts.play_session.webbrowser.open')
    @patch("scripts.play_session.sys.stdin.readline",return_value="\n")
    def test_play_fallback(self,readline,browse,wait,prompt,cloud,*rest):
        c=cloud.return_value
        c.call.side_effect=[{'device':dict(name='fake',label='Dragon Poker - PvE 01',state='stopped')},
                            {'balance_cents':996,'balance':'test'},dict(packages=['com.android.vending']),
                            {'ok':True},{'balance':'test'}]
        c.lease.return_value=nullcontext()
        p.main()
        action=c.call.call_args_list[3].args[-1]
        self.assertEqual(action['intent']['data'],'market://details?id='+p.PACKAGE)
        self.assertEqual(action['intent']['package'],'com.android.vending')
        c.observe.assert_not_called()
        c.act.assert_not_called()

    @patch('scripts.play_session.webbrowser.open')
    @patch('scripts.play_session.select.select',return_value=([0],[],[]))
    @patch('scripts.play_session.sys.stdin.readline',side_effect=['p\n','g\n','\n'])
    def test_shortcuts_and_privacy(self,read,wait,browser):
        c=Mock(path='/devices/test')
        c.call.return_value={'packages':[p.PACKAGE,p.PLAY]}
        p.manual(c)
        self.assertEqual(c.call.call_count,2)
        self.assertEqual(c.call.call_args.args[2]['intent']['data'],'market://details?id='+p.PACKAGE)
        self.assertEqual(c.act.call_count,2)
        self.assertEqual(c.act.call_args.args[0],{'op':'open_app','package':p.PACKAGE})
        c.observe.assert_not_called()
        self.assertEqual(read.call_count,3)

    @patch('scripts.play_session.webbrowser.open')
    @patch('scripts.play_session.select.select',return_value=([],[],[]))
    @patch('scripts.play_session.sys.stdin.readline')
    def test_timeout_never_reads_input(self,read,wait,browser):
        c=Mock(path='/devices/test')
        c.call.return_value={'packages':[p.PACKAGE]}
        with patch('scripts.play_session.time.time',side_effect=[10.,10.,11.,611.]):
            p.manual(c)
        self.assertEqual(wait.call_count,2)
        read.assert_not_called()
        c.observe.assert_not_called()
        self.assertLessEqual(wait.call_args.args[3],600)

    @patch('scripts.play_session.webbrowser.open')
    @patch('scripts.play_session.Path.read_text',return_value='{"name":"fake"}')
    @patch('scripts.play_session.api_key',return_value='test')
    @patch('scripts.play_session.Clousd')
    def test_running_phone_untouched(self,cloud,key,record,browser):
        c=cloud.return_value
        c.call.return_value={'device':{'name':'fake','label':p.LABEL,'state':'running'}}
        p.main()
        browser.assert_called_once_with(p.DASHBOARD)
        c.lease.assert_not_called()
        c.act.assert_not_called()
        c.observe.assert_not_called()

    def test_missing_detail_label_uses_exact_inventory_entry(self):
        client=Mock()
        client.call.return_value={'device':dict(name='fake',state='stopped')}
        client.devices.return_value=[dict(name='fake',state='stopped',label=p.LABEL,android='14'),
                                     dict(name='other',state='running',label=p.LABEL)]
        self.assertTrue(p.verify_phone(client,'fake'))
        client.devices.assert_called_once()
        client.devices.return_value[0]['state']='running'
        self.assertFalse(p.verify_phone(client,'fake'))

    def test_unknown_or_conflicting_devices_fail_closed(self):
        client=Mock()
        for row,inventory in [
            (dict(name='other',label=p.LABEL,state='stopped'),[]),
            (dict(name='fake',label='other',state='stopped'),[]),
            (dict(name='fake',state='stopped'),[dict(name='other',label=p.LABEL)]),
            (dict(name='fake',state='stopped'),[dict(name='fake',label='other')]),
            (dict(name='fake',state='stopped'),[dict(name='fake',label=p.LABEL)]*2),
            (dict(name='fake',state='stopped',kind='physical'),[dict(name='fake',label=p.LABEL)])]:
            with self.subTest(row=row,inventory=inventory):
                client.call.return_value={'device':row}
                client.devices.return_value=inventory
                with self.assertRaises(RuntimeError):
                    p.verify_phone(client,'fake')
        client.lease.assert_not_called()

    @patch('scripts.play_session.Path.read_text',return_value='{"name":"fake"}')
    @patch('scripts.play_session.api_key',return_value='test')
    @patch('scripts.play_session.Clousd')
    @patch('builtins.input',side_effect=AssertionError('Unexpected input'))
    @patch('scripts.play_session.select.select',return_value=([],[],[]))
    @patch('scripts.play_session.webbrowser.open')
    def test_open_store_direct_after_install(self,browse,wait,prompt,cloud,*rest):
        c=cloud.return_value
        c.call.side_effect=[{'device':dict(name='fake',state='stopped',label=p.LABEL)},
                            {'balance_cents':970,'balance':'test'},dict(packages=[p.PACKAGE,p.PLAY]),
                            {'ok':True},{'balance':'test'}]
        c.lease.return_value=nullcontext()
        with patch('scripts.play_session.time.time',side_effect=[10.,10.,610.]):
            p.main(play_now=True)
        c.lease.assert_called_once_with(True)
        self.assertEqual(c.call.call_args_list[3].args[-1]['intent']['data'],'market://details?id='+p.PACKAGE)
        browse.assert_called_once_with(p.DASHBOARD)
        c.act.assert_not_called()
        c.observe.assert_not_called()
        wait.assert_called_once()
        self.assertLessEqual(wait.call_args.args[3],600)
