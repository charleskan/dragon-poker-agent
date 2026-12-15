import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np

from drapo.policy import parse, value, decide, RUNS
from drapo.vision import Reader, Board
from drapo.device import Clousd, Frame, PACKAGE
from drapo.route import Route, teach
from drapo.runtime import Gate, run

BOARD = Board((5,6,8), (3,7,10,13), 737, .96)
BLACK = np.zeros((1136,640,3),np.uint8)
FRAME = Frame(BLACK, PACKAGE, 640,1136)


class PolicyTest(unittest.TestCase):
    def test_four_card(self):
        self.assertEqual(value((2,3,4,5,9))[0], 'straight')
        self.assertEqual(decide((5,6,8),(3,7,10,13))[0]['rank'],'7')

    def test_ace(self):
        self.assertEqual(value(tuple(sorted(parse('Q K A 2 3'))))[0], 'mini')
        self.assertEqual(value(tuple(sorted(parse('10 J Q K A'))))[0], 'straight')
        self.assertEqual(value(tuple(sorted(parse('A 2 3 4 5'))))[0], 'straight')

    def test_special(self):
        for hand, result in [('7 7 7 7 7','lucky_seven'),('3 3 3 5 5','full_house'),
                             ('3 9 9 10 10','two_pair'), ('7 7 7 2 5','three_seven')]:
            self.assertEqual(value(parse(hand))[0],result)

    def test_bad_input(self):
        for hand in [(1,1,2,3),(2,3,4),(1,2,3,14)]:
            with self.assertRaises(ValueError):
                decide((),hand)
    def test_repeatable(self):
        for strategy in ('cpu','mixed','human'):
            self.assertEqual(decide((),BOARD.hand,strategy), decide((),BOARD.hand,strategy))


class RuntimeTest(unittest.TestCase):
    def test_no_false_card(self):
        self.assertIsNone(Reader().read(BLACK))

    def test_hysteresis(self):
        gate = Gate()
        self.assertFalse(gate.update(BOARD,.9,0))
        self.assertTrue(gate.update(BOARD,.9,.35))
        gate.update(None,.9,.5)
        gate.update(None,.3,.6)
        self.assertFalse(gate.update(BOARD,.9,.7))
        self.assertFalse(gate.update(BOARD,.9,.8))
        gate.update(None,.2,1)
        gate.update(None,.2,1.2)
        self.assertFalse(gate.update(BOARD,.9,1.3))
        self.assertTrue(gate.update(BOARD,.9,1.6))

    def test_late_cue(self):
        g = Gate()
        g.update(BOARD,.87,1)
        self.assertFalse(g.update(BOARD,.87,4))

    def test_initial_deal_can_precede_playable_cards(self):
        for fresh in (True,False):
            g=Gate()
            self.assertFalse(g.update(None,.89,1))
            self.assertFalse(g.update(BOARD,.88,3.52,full_timer=fresh))
            self.assertEqual(g.update(BOARD,.89,3.77,full_timer=True),fresh)
            g.unsent(BOARD)
            self.assertFalse(g.update(BOARD,.89,6.6,full_timer=True))
            self.assertFalse(g.update(BOARD,.89,6.9,full_timer=True))

    def test_hand_reposition_needs_new_observation(self):
        g=Gate()
        shifted=Board(BOARD.field,BOARD.hand,BOARD.y+90,BOARD.confidence)
        self.assertFalse(g.update(BOARD,.91,0))
        self.assertFalse(g.update(shifted,.91,.45))
        self.assertTrue(g.update(shifted,.91,.90))

    def test_dynamic_menu(self):
        rng = np.random.default_rng(42)
        img = BLACK.copy()
        img[80:120,200:360] = rng.integers(0,255,(40,160,3))
        img[300:350,110:190] = rng.integers(0,255,(50,80,3))
        with tempfile.TemporaryDirectory() as path:
            teach(img,[(200,80,160,40),(110,300,80,50)],Path(path)/'replay.npz')
            route = Route(path)
            img[700:750,250:330] = img[300:350,110:190]
            frame = Frame(img,PACKAGE,640,1136)
            self.assertIsNone(route.match(frame))
            img[300:350,110:190] = 0
            self.assertEqual(route.match(frame)[1],dict(op='tap',x=290,y=725))
            img[:120] = 0
            self.assertIsNone(route.match(frame))

    def trial(self, i, live=True, slow=False, game=PACKAGE):
        args=SimpleNamespace(route='tests/empty',seconds=30,idle=25,limit=10,launch=False,
                             team='mixed',execute=live)
        actions = []
        stop = threading.Event()
        clock = [0.]
        seen = [0]
        def observe():
            seen[0] += 1
            clock[0] += 1.3 if slow else .25
            if seen[0] == 4:
                stop.set()
            return Frame(BLACK,game,640,1136)
        phone = SimpleNamespace(name=str(i), observe=observe, act=actions.append)
        run(phone,args,stop,lambda:clock[0])
        return actions

    @patch('drapo.runtime.Reader')
    def test_four_workers(self, reader):
        reader.side_effect = lambda: SimpleNamespace(detail={'marker':.9},read=lambda _:BOARD)
        with redirect_stdout(io.StringIO()), ThreadPoolExecutor(4) as p:
            observed = list(p.map(self.trial,range(4)))
            self.assertEqual(observed,[[BOARD.swipe(2,640,1136)]]*4)
            self.assertEqual(self.trial(0,live=False),[])
            self.assertEqual(self.trial(0,slow=True),[])
            with self.assertRaises(RuntimeError):
                self.trial(0,game='other.app')


class CloudTest(unittest.TestCase):
    @patch('drapo.device.time.sleep')
    def test_leases(self, sleep):
        client = Clousd('fake','demo')
        client.state = Mock(side_effect=['stopped','running','running','stopped'])
        client.power = Mock()
        client.devices = Mock(return_value=[dict(name='demo', state='stopped')])
        with self.assertRaisesRegex(RuntimeError,'disconnect'):
            with client.lease(True):
                raise RuntimeError('disconnect')
        self.assertEqual([a.args[0] for a in client.power.call_args_list],['start','stop'])

    @patch('drapo.device.time.sleep')
    def test_stop_with_timed_out_and_stale_reads(self, sleep):
        import requests
        c=Clousd('fake','x')
        c.state=Mock(side_effect=[requests.ReadTimeout(), 'stopped','running','stopped'])
        c.devices=Mock(side_effect=[[dict(name='x',state='running')],[dict(name='x',state='stopped')]])
        c.power=Mock()
        c.stop_owned()
        self.assertEqual(c.power.call_count,2)

    def test_uncached_status(self):
        c=Clousd('fake','x')
        c.http=Mock()
        c.http.request.return_value.status_code=200
        c.http.request.return_value.json.return_value={'device':dict(name='x',state='stopped')}
        self.assertEqual(c.state(),'stopped')
        self.assertIn('_ts',c.http.request.call_args.kwargs['params'])

    def test_attach_preserves_running(self):
        client = Clousd('fake','demo')
        client.state = Mock(return_value='running')
        client.power = Mock()
        with client.lease(False):
            pass
        with self.assertRaises(RuntimeError):
            with client.lease(True):
                pass
        client.power.assert_not_called()

    def test_payment_blocked(self):
        c = Clousd('fake','demo')
        c.http = Mock()
        c.http.request.return_value.status_code = 402
        with self.assertRaisesRegex(RuntimeError,'Payment required'):
            c.power('start')
        self.assertEqual(c.http.request.call_count,1)

    def test_rejected_start_cannot_stop_concurrent_owner(self):
        for status in (402,403,409,429):
            c=Clousd('fake','demo')
            c.state=Mock(return_value='stopped')
            c.stop_owned=Mock()
            c.http.request=Mock(return_value=Mock(status_code=status))
            with self.assertRaises(RuntimeError):
                with c.lease(True):self.fail('should not start')
            c.stop_owned.assert_not_called()

    def test_lost_start_ack_still_checks_for_shutdown(self):
        import requests
        c=Clousd('fake','demo')
        c.state=Mock(return_value='stopped')
        c.stop_owned=Mock()
        c.http.request=Mock(side_effect=requests.ReadTimeout())
        with self.assertRaises(requests.ReadTimeout):
            with c.lease(True):self.fail('should not attach')
        c.stop_owned.assert_called_once()
        c.http.request.assert_called_once()

    def test_observe_and_action(self):
        c = Clousd('fake','demo')
        b64=base64.b64encode(cv.imencode('.png',BLACK)[1]).decode()
        c.call = Mock(return_value={'screen':{'w':1280,'h':2272},
                                    'image':{'data':b64},'package':PACKAGE, 'seq':42})
        f = c.observe()
        self.assertEqual(f.image.shape,BLACK.shape)
        self.assertEqual(f.width,1280)
        c.act(BOARD.swipe(2,f.width,f.height),frame=f)
        c.call.assert_called_with('POST','/devices/demo/act',
                                  dict(op='swipe',x=488,y=1698,x2=488,y2=1268,ms=165,seq=42,settle=False))

    def test_input_needs_game_observation(self):
        c=Clousd('fake','demo')
        c.http=Mock()
        for f in [None, FRAME, Frame(BLACK,'other.app',640,1136,11),
                  Frame(BLACK,PACKAGE,640,1136,False),Frame(BLACK,PACKAGE,640,1136,-1)]:
            with self.assertRaises(RuntimeError):
                c.act(dict(op='tap',x=99,y=204),frame=f)
        c.http.request.assert_not_called()

    def test_conflict_never_retries(self):
        c=Clousd('fake','demo')
        c.http=Mock()
        c.http.request.return_value.status_code=409
        with self.assertRaisesRegex(RuntimeError,'Action cancelled'):
            c.act(BOARD.swipe(2,640,1136),frame=Frame(BLACK,PACKAGE,640,1136,11))
        self.assertEqual(c.http.request.call_count,1)
        self.assertEqual(c.http.request.call_args.kwargs['json']['seq'],11)

    @patch('drapo.device.time.sleep')
    def test_poll_job(self, sleep):
        c=Clousd('fake','x')
        c.call=Mock(side_effect=[{'job':{'id':'1','state':'running'}},{'job':{'state':'done'}}])
        c.power('start')
        self.assertEqual(c.call.call_args.args, ('GET','/jobs/1'))
