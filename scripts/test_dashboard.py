import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from drapo.stamina import parse
from scripts.dashboard import Panel, cents, describe_error


def request(**extra):
    return dict({'action':'run','confirmed':True,'count':2,'id':'ranma-easy','sp':'absolute'},**extra)


class Strip(unittest.TestCase):
    def test_exact_account_amount(self):
        self.assertEqual(cents('$0.00'),0)
        self.assertEqual(cents('$19.03'),1903)
        for invalid in (None,0,'$12.5','-$1.00','0.00','$1.202',{},'USD'):
            self.assertIsNone(cents(invalid))

    def rows(self,values):
        return [dict(y=n*120+14,h=88,text=value,confidence=1) for n,value in enumerate(values)]

    def test_requires_fraction_and_same_current_crop(self):
        full=['88/42','88 / 42','88/ 42','88','']
        self.assertEqual(parse(self.rows(full+['88','88','88'])),(88,42))
        self.assertIsNone(parse(self.rows(full+['8','88','8'])))
        self.assertIsNone(parse(self.rows(['8842']*5+['88']*5)))
        self.assertIsNone(parse(self.rows(['88/42','08/42','8/42','','']+['88']*5)))
        self.assertIsNone(parse(self.rows(['88/42']*5+['88'])))
        self.assertIsNone(parse(self.rows(['88/42','83/42','88/42','','']+['88']*5)))
        self.assertEqual(parse(self.rows(['0/42']*5+['0']*5)),(0,42))
        self.assertEqual(parse(self.rows(['114/44']*5+['114']*5)),(114,44))


class Desktop(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/'dashboard'
        self.messages=[]
        self.app=Panel(self.messages.append,root=self.root)
        self.addCleanup(self.app.close)
        for name in ('handset','session','keep_awake','exclusive'):
            ctx=patch('scripts.dashboard.'+name)
            setattr(self,name,ctx.start())
            self.addCleanup(ctx.stop)
        self.handset.return_value.name='secret-serial'
        # Replaying the fixture must also work after the real festival ends.
        active=patch('drapo.quests.Quest.expired',return_value=False)
        active.start()
        self.addCleanup(active.stop)
        reader=patch('scripts.dashboard.READER',Path(sys.executable))
        reader.start()
        self.addCleanup(reader.stop)
        self.logdir=TemporaryDirectory()
        self.addCleanup(self.logdir.cleanup)
        ctx=patch('scripts.dashboard.RUNS_DIR',Path(self.logdir.name))
        ctx.start()
        self.addCleanup(ctx.stop)

    def finish(self):
        self.app.thread.join(6)
        self.assertFalse(self.app.thread.is_alive())
        return self.app.history[0]

    def test_view_and_malformed_requests_never_connect(self):
        self.app.handle({'action':'hello'})
        self.assertEqual(self.messages[-1]['type'],'ready')
        for bad in [dict(count=x) for x in (True,0,'1',2.5,21)]+[
            {'confirmed':1},{'confirmed':False},{'id':'../../secrets'},{'sp':'buy'},
            {'id':'ranma-dragon'},{'id':[]},{'action':'tap'}]:
            self.app.handle(request(**bad))
            self.assertEqual(self.messages[-1]['type'],'issue')
        self.assertIsNone(self.app.thread)
        self.handset.assert_not_called()
        self.session.assert_not_called()

    def test_live_is_explicit_and_rejects_expired_event(self):
        with patch('drapo.quests.Quest.expired',return_value=True):
            self.app.handle(request())
        self.handset.assert_not_called()
        self.assertEqual(self.messages[-1]['type'],'issue')
        self.app.offline=True
        self.app.handle(request())
        self.app.handle(dict(action='refresh'))
        self.handset.assert_not_called()

    def test_clean_lifecycle_history_and_sanitized_report(self):
        def fake(phone,args,stop):
            self.assertEqual(args.quest,'ranma-easy')
            self.assertEqual(args.runs,2)
            args.status('idle',balance='$4.32')
            args.status('boot')
            args.status('login')
            args.report(device='secret-serial',page='difficulty')
            args.report(device='secret-serial',sent=True,pick={'rank':'9'},field=['8'],
                        hand=['9','K','2','5'],total_ms=74)
            args.report(play='seen_on_field')
            args.report(sp_result='expired')
            args.report(stamina=88,capacity=42)
            args.report(victory=1)
            args.report(returned='difficulty',results=1)
            args.report(victory=2)
            args.report(returned='difficulty',results=2)
            args.status('shutdown')
            args.status('off')
            args.status('balance',balance='$4.28')
            return 2
        self.session.side_effect=fake
        self.app.handle(request())
        d=self.finish()
        self.assertEqual((d['power'],d['result'],d['done'],d['verified'],d['victories']),
                         ('stopped','success',2,1,2))
        self.assertEqual(self.app.device['balance'],'$4.28')
        self.assertEqual(d['balanceChangeCents'],-4)
        self.assertTrue(any(row['tone']=='warn' and '未能確認絶発' in row['text'] for row in d['events']))
        again=Panel(self.messages.append,root=self.root)
        self.assertEqual(again.history,[d])
        self.assertNotIn('secret-serial',json.dumps(self.messages))
        self.assertNotIn('secret-serial',next(Path(self.logdir.name).glob('*.jsonl')).read_text())

    def test_missing_vision_reader_never_connects_or_reuses_old_shutdown(self):
        self.app.set_device('stopped','$4.32')
        with patch('scripts.dashboard.sys.platform','darwin'),patch('scripts.dashboard.READER',self.root/'missing'):
            self.app.handle(request(id='green'))
            d=self.finish()
        self.assertEqual(d['result'],'error')
        self.assertIn('Drapo.command',d['message'])
        self.assertIsNone(d['power'])
        self.assertNotIn('balanceChangeCents',d)
        self.handset.assert_not_called()
        self.session.assert_not_called()

    def test_delayed_or_missing_billing_is_not_an_estimate(self):
        def fake(phone,args,stop):
            args.status('idle',balance='$4.31')
            args.status('boot')
            args.status('off')
            args.status('balance_unknown')
            return 0
        self.session.side_effect=fake
        self.app.handle(request(id='green'))
        d=self.finish()
        self.assertNotIn('balanceChangeCents',d)
        self.assertIsNone(self.app.device['balance'])

    def test_close_requests_stop_then_joins_during_cleanup(self):
        entered=Event()
        exit_seen=Event()
        def fake(phone,args,stop):
            args.status('boot')
            entered.set()
            if stop.wait(3):
                exit_seen.set()
            args.status('shutdown')
            args.status('off')
            return 0
        self.session.side_effect=fake
        self.app.handle(request(id='blue'))
        self.assertTrue(entered.wait(2))
        self.app.handle(request())
        self.assertEqual(self.messages[-1]['type'],'issue')
        self.app.close()
        self.assertTrue(exit_seen.is_set())
        self.assertEqual(self.session.call_count,1)
        self.assertEqual(self.app.history[0]['power'],'stopped')
        self.assertEqual(self.app.history[0]['result'],'stopped')

    def test_finish_round_does_not_interrupt_the_hand(self):
        ready=Event()
        def fake(phone,args,stop):
            ready.set()
            if args.finish_round.wait(2) and not stop.is_set():
                args.report(returned='stage',results=1)
                args.status('off')
                return 1
            raise RuntimeError('unexpected')
        self.session.side_effect=fake
        self.app.handle(request(id='red'))
        self.assertTrue(ready.wait(1))
        self.app.handle({'action':'finish'})
        d=self.finish()
        self.assertEqual((d['result'],d['done']),('stopped',1))

    def test_defeat_and_shutdown_failure_are_not_success(self):
        def loss(phone,args,stop):
            args.report(stopped='defeat')
            args.status('off')
            return 0
        self.session.side_effect=loss
        self.app.handle(request())
        d=self.finish()
        self.assertEqual(d['result'],'incomplete')
        self.assertIn('戰敗',d['message'])
        def broken(phone,args,stop):
            args.status('boot')
            raise RuntimeError('secret-serial')
        self.session.side_effect=broken
        self.app.handle(request())
        d=self.finish()
        self.assertEqual((d['result'],d['power']),('error','unknown'))
        self.assertIn('Clousd',d['message'])
        self.assertNotIn('secret-serial',json.dumps(self.messages))

    def test_refresh_is_read_only(self):
        self.handset.return_value.call.return_value={'balance':'$1.20'}
        with patch('scripts.dashboard.verify_phone',return_value=True):
            self.app.handle({'action':'refresh'})
            self.app.thread.join(2)
        self.session.assert_not_called()
        self.assertEqual(self.messages[-1]['device']['balance'],'$1.20')
        self.handset.return_value.call.assert_called_once_with('GET','/balance')
        self.handset.return_value.act.assert_not_called()

    def test_service_exception_not_disclosed(self):
        self.assertNotIn('CL-KEY',describe_error(RuntimeError('api bad CL-KEY')))
        self.assertNotIn('CL-KEY',describe_error(RuntimeError('foreground CL-KEY')))
