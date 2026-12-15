from contextlib import contextmanager,redirect_stdout
from io import StringIO
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

from scripts.farm import options,session,reporter


class Launcher(TestCase):
    def setUp(self):
        self.phone=Mock()
        self.phone.call.return_value={'balance':'mock','balance_cents':200}
        self.phone.name='registered'
        self.trace=[]
        @contextmanager
        def lease(manage):
            self.assertTrue(manage)
            self.trace.append('start')
            try:
                yield self.phone
            finally:
                self.trace.append('stop')
        self.phone.lease=lease
        self.stop=Event()
        for name in ['verify_phone','known_route','warm_policy','run_live']:
            ctx=patch('scripts.farm.'+name)
            setattr(self,name,ctx.start())
            self.addCleanup(ctx.stop)
        self.verify_phone.return_value=True
        self.run_live.return_value=2
        stream=redirect_stdout(StringIO())
        stream.__enter__()
        self.addCleanup(stream.__exit__,None,None,None)

    def test_success(self):
        args=options(2)
        self.assertEqual(session(self.phone,args,self.stop),2)
        self.assertEqual(self.trace,['start','stop'])
        self.run_live.assert_awaited_once_with(self.phone,args,self.stop)
        self.assertEqual(self.phone.call.call_count,2)
        self.assertTrue(args.execute and args.launch)
        self.assertTrue(args.grassland)
        self.assertEqual(args.runs,2)
        self.assertEqual(args.sp,'absolute')
        self.assertEqual(options(1,'both').sp,'both')
        with self.assertRaises(ValueError):
            options(1,'capture')

    def test_web_rechecks_enrolled_label_after_cloud_restore(self):
        args=options(1)
        args.phone_label="Approved handset"
        self.verify_phone.side_effect=[True,RuntimeError("wrong label")]
        with self.assertRaisesRegex(RuntimeError,"wrong label"):
            session(self.phone,args,self.stop)
        self.assertEqual(self.trace,['start','stop'])
        self.run_live.assert_not_awaited()
        self.assertEqual([c.args[-1] for c in self.verify_phone.call_args_list],
                         ['Approved handset','Approved handset'])

    def test_summary_omits_device_and_separates_menu_from_card_latency(self):
        log=StringIO()
        out=StringIO()
        show=reporter(log)
        with redirect_stdout(out):
            show(device='do-not-log',page='dungeon',sent=True,total_ms=900)
            for ms in (1300,1500):
                show(device='do-not-log',sent=True,total_ms=ms,field=['9'],
                     hand=['8','2','4','6'],pick={'rank':'8'})
            show(device='do-not-log',confirmed_cards=1,discarded=3)
        self.assertNotIn('do-not-log',log.getvalue()+out.getvalue())
        self.assertIn('1/2 手',out.getvalue())
        self.assertIn('1,400 ms',out.getvalue())
        self.assertIn('取消 3 次',out.getvalue())

    def test_no_cards_has_no_latency_estimate(self):
        out=StringIO()
        with redirect_stdout(out):
            reporter(StringIO())(confirmed_cards=0,discarded=0)
        self.assertIn('沒有送出牌',out.getvalue())
        self.assertNotIn('ms',out.getvalue())

    def test_skill_taps_are_not_proof_of_selection_or_play(self):
        out=StringIO()
        with redirect_stdout(out):
            show=reporter(StringIO())
            show(sp='open',sent=True)
            show(sp='absolute',sent=True)
            show(sp='selection_unconfirmed')
            show(confirmed_cards=0)
        self.assertIn('選用絶発 0/1',out.getvalue())
        self.assertIn('沒有送出牌',out.getvalue())

    def test_disconnect_still_powers_off(self):
        self.run_live.side_effect=RuntimeError('stream ended')
        with self.assertRaisesRegex(RuntimeError,'stream ended'):
            session(self.phone,options(1),self.stop)
        self.assertEqual(self.trace,['start','stop'])

    def test_interrupted_run_checks_balance_only_after_verified_power_down(self):
        self.run_live.side_effect=RuntimeError('stream ended')
        self.phone.state.return_value='stopped'
        self.phone.devices.return_value=[dict(name='registered',state='stopped')]
        self.phone.call.side_effect=[dict(balance='$4.22',balance_cents=422),dict(balance='$4.21')]
        args=options(1)
        phases=[]
        args.status=lambda key,**values:phases.append((key,values))
        with self.assertRaisesRegex(RuntimeError,'stream ended'):
            session(self.phone,args,self.stop)
        self.assertEqual(phases[-2:],[('off',{}),('balance',dict(balance='$4.21'))])

    def test_never_takes_over_an_existing_session(self):
        self.verify_phone.return_value=False
        with self.assertRaises(RuntimeError):
            session(self.phone,options(2),self.stop)
        self.assertFalse(self.trace)

    def test_reject_ambiguous_or_absent_profile(self):
        self.known_route.side_effect=ValueError('missing')
        with self.assertRaises(RuntimeError):
            session(self.phone,options(2),self.stop)
        self.assertFalse(self.trace)

    def test_reject_no_balance_or_excessive_request(self):
        for n in (0,-1,21):
            with self.assertRaises(ValueError):
                options(n)
        self.phone.call.return_value['balance_cents']=0
        with self.assertRaises(RuntimeError):
            session(self.phone,options(1),self.stop)
        self.assertFalse(self.trace)
