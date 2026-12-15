from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np
import requests

from drapo.device import Clousd, Frame, PACKAGE
from drapo.runtime import Gate, Runs, analyze
from drapo.route import teach,Route
from drapo.stream import confirm_same
from drapo.vision import Board, Reader, dialogue_waiting


class MaskedCards(unittest.TestCase):
    def test_disabled_best_choice_is_never_sent(self):
        board=Board((5,6,8),(3,7,10,13),737,.92,(4,))
        self.assertEqual(analyze(board,'cpu',1080,2400)['pick']['slot'],4)
        with self.assertRaises(ValueError):
            board.swipe(2,1080,2400)

    def test_mask_change_requires_two_stable_frames(self):
        old=Board((5,6,8),(3,7,10,13),737,.92)
        new=Board(old.field,old.hand,old.y,.90,(2,))
        self.assertFalse(confirm_same(old,None,new,None))
        g=Gate()
        self.assertFalse(g.update(old,.91,0))
        self.assertFalse(g.update(new,.91,.1))
        self.assertTrue(g.update(new,.91,.2))

    def test_unreadable_or_all_dim_no_gesture(self):
        reader=Reader()
        reader.find_marker=Mock(return_value=(864,.88))
        reader.rank=Mock(side_effect=AssertionError('No visible hand'))
        for intensity in (0,50,80,138,160):
            self.assertIsNone(reader.read(np.full((1200,640,3),intensity,np.uint8)))

    def test_white_down_triangle_rejected_only_on_dark_panel(self):
        screen=np.zeros((1200,640,3),np.uint8)
        cv.fillConvexPoly(screen,np.array([[608,380],[624,380],[616,393]]),(250,250,250))
        self.assertTrue(dialogue_waiting(screen))
        screen[355:410,535:590]=220
        self.assertFalse(dialogue_waiting(screen))

    def test_hint_still_waits_while_arrow_blinks(self):
        screen=np.zeros((1200,640,3),np.uint8)
        panel=screen[100:243]
        panel[:60,10:60,2]=245
        for y in (35,62,89):
            panel[y:y+10,175:260]=240
        self.assertTrue(dialogue_waiting(screen,937))
        panel[35:45]=0
        panel[89:99]=0
        self.assertFalse(dialogue_waiting(screen,937))


class SlowPower(unittest.TestCase):
    @patch('drapo.device.time.sleep')
    def test_404_only_tolerated_for_details_of_accepted_start(self,_sleep):
        from drapo.device import DeviceNotListed
        phone=Clousd('test','first')
        phone.stop_owned=Mock()
        def response(status,**data):
            reply=Mock(status_code=status)
            reply.json.return_value=data
            return reply
        missing=response(404)
        powering=response(200,job={'id':'job-1','state':'running'})
        off=response(200,device={'name':'first','state':'stopped'})
        on=response(200,device={'name':'first','state':'running'})
        done=response(200,job={'state':'done'})
        phone.http.request=Mock(side_effect=[missing,off,powering,*([powering]*5),
                                             missing,done,missing,on,missing])
        with self.assertRaises(DeviceNotListed):
            with phone.lease(True):
                self.fail("Missing before start must not be accepted")
        phone.stop_owned.assert_not_called()
        with phone.lease(True):
            self.assertTrue(phone.start_handle)
        self.assertIsNone(phone.start_handle)
        with self.assertRaises(DeviceNotListed):
            phone.state()
        self.assertEqual(sum(c.args[0]=='POST' for c in phone.http.request.call_args_list),1)
        phone.stop_owned.assert_called_once_with(unsettled=False)

    @patch('drapo.device.time.sleep')
    def test_job_lookup_404_is_not_a_ready_handset(self,_sleep):
        phone=Clousd('test','first')
        phone.state=Mock(return_value="stopped")
        phone.stop_owned=Mock()
        accepted=Mock(status_code=202)
        accepted.json.return_value={'job':{'state':'running','id':'1'}}
        phone.http.request=Mock(side_effect=[accepted,Mock(status_code=404)])
        with self.assertRaisesRegex(RuntimeError,'HTTP 404'):
            with phone.lease(True):
                self.fail('A missing job must prevent gameplay')
        phone.stop_owned.assert_called_once_with(unsettled=True)

    @patch('drapo.device.time.sleep')
    def test_start_survives_lost_status_and_missing_echoed_job_id(self,_sleep):
        from drapo.device import TemporaryReadError
        phone=Clousd('test','first')
        phone.call=Mock(side_effect=[{'job':dict(id='from-server',state='running')},
                                     requests.ReadTimeout(),TemporaryReadError(),
                                     {'job':dict(state='running')},{'job':dict(state='done')}])
        phone.power('start')
        calls=[c.args for c in phone.call.call_args_list]
        self.assertEqual(calls,[('POST','/devices/first/start')]+[('GET','/jobs/from-server')]*4)

    @patch('drapo.device.time.sleep')
    def test_completed_start_with_phone_still_initializing(self,_sleep):
        phone=Clousd('test','first')
        phone.state=Mock(side_effect=['stopped','starting','creating','running'])
        phone.power=Mock()
        phone.stop_owned=Mock()
        with phone.lease(True):
            self.assertEqual(phone.state.call_count,4)
        phone.power.assert_called_once_with('start')
        phone.stop_owned.assert_called_once_with(unsettled=False)

    @patch('drapo.device.time.sleep')
    def test_status_failures_are_bounded_and_cancel_without_second_start(self,_sleep):
        phone=Clousd('test','first')
        phone.state=Mock(return_value='stopped')
        phone.call=Mock(side_effect=[{'job':dict(id='one',state='running')}]+[requests.ReadTimeout()]*4)
        phone.stop_owned=Mock()
        with self.assertRaises(requests.ReadTimeout):
            with phone.lease(True):
                self.fail("A phone was never verified")
        self.assertEqual([c.args[0] for c in phone.call.call_args_list],['POST']+['GET']*4)
        phone.stop_owned.assert_called_once_with(unsettled=True)

    @patch('drapo.device.time.sleep')
    def test_one_retry_for_busy_screen_never_for_gesture(self,_sleep):
        phone=Clousd('test','first')
        busy=Mock(status_code=409)
        fresh=Mock(status_code=200)
        fresh.json.return_value={'seq':2}
        phone.http.request=Mock(side_effect=[busy,fresh,busy])
        self.assertEqual(phone.call('GET',phone.path+'/observe?w=720&ui=0'),{'seq':2})
        with self.assertRaisesRegex(RuntimeError,'cancelled'):
            phone.call('POST',phone.path+'/act',dict(op='tap'))
        self.assertEqual(phone.http.request.call_count,3)

    @patch('drapo.device.time.sleep')
    def test_truncated_read_but_never_truncated_write_retried(self,_sleep):
        phone=Clousd('test','first')
        lost=requests.exceptions.ChunkedEncodingError
        fresh=Mock(status_code=200)
        fresh.json.return_value={'seq':2}
        phone.http.request=Mock(side_effect=[lost(),fresh,lost()])
        self.assertEqual(phone.call('GET',phone.path+'/observe?w=720&ui=0'),{'seq':2})
        with self.assertRaises(lost):
            phone.call('POST',phone.path+'/act',dict(op='tap'))
        self.assertEqual(phone.http.request.call_count,3)

    @patch('drapo.device.time.sleep')
    def test_start_job_lags_running_hardware(self,_sleep):
        phone=Clousd('fake','first')
        phone.state=Mock(return_value='running')
        phone.devices=Mock(side_effect=[[dict(name='other',state='running')],
                                        [dict(name='first',state='running')]])
        phone.call=Mock(return_value={'job':dict(state='running',id=11)})
        phone.power('start')
        self.assertEqual(phone.state.call_count,2)
        self.assertEqual(phone.devices.call_count,2)
        self.assertEqual(phone.call.call_count,11)

    def test_sleep_while_starting_closes_lease_without_play(self):
        phone=Clousd('fake','first')
        phone.state=Mock(side_effect=['stopped','running'])
        phone.power=Mock()
        phone.stop_owned=Mock()
        with patch('drapo.device.time.time',side_effect=[1.,1.,901.]):
            with self.assertRaisesRegex(RuntimeError,'Clock changed while starting'):
                with phone.lease(True):
                    self.fail('A stale session must never start play')
        phone.power.assert_called_once_with('start')
        phone.stop_owned.assert_called_once()

    @patch('drapo.device.time.sleep')
    def test_lost_start_cannot_exhaust_stops_during_provisioning(self,sleep):
        phone=Clousd('fake','first')
        phone.state=Mock(side_effect=['stopped']+['starting']*15+['running','stopped','stopped'])
        phone.power=Mock(side_effect=[requests.ReadTimeout(),None])
        phone.call=Mock(return_value={'jobs':[]})
        phone.devices=Mock(return_value=[dict(name='first',state='stopped')])
        with self.assertRaises(requests.ReadTimeout):
            with phone.lease(True):
                self.fail('No game input after uncertain start')
        self.assertEqual([c.args[0] for c in phone.power.call_args_list],['start','stop'])
        self.assertEqual(sum(c.args==(5,) for c in sleep.call_args_list),15)

    @patch('drapo.device.time.sleep')
    def test_late_job_precedes_inventory_and_never_starts_twice(self,sleep):
        phone=Clousd('fake','first')
        phone.state=Mock(side_effect=['stopped','stopped','starting','running','stopped','stopped'])
        phone.call=Mock(side_effect=[{'jobs':[dict(phone='first',kind='create',state='running')]},
                                     {'jobs':[dict(phone='other',kind='create',state='running')]}])
        phone.power=Mock(side_effect=[requests.ReadTimeout(),None])
        phone.devices=Mock(return_value=[dict(name='first',state='stopped')])
        with self.assertRaises(requests.ReadTimeout):
            with phone.lease(True):
                self.fail('Should not play')
        self.assertEqual([c.args[0] for c in phone.power.call_args_list],['start','stop'])

    @patch('drapo.device.time.sleep')
    def test_connection_drop_can_repeat_get_but_never_act(self,_sleep):
        phone=Clousd('fake','first')
        good=Mock(status_code=200)
        good.json.return_value={'device':dict(state='running',name='first')}
        phone.http.request=Mock(side_effect=[requests.ConnectionError(),good,
                                            requests.ReadTimeout(),good])
        self.assertEqual(phone.state(),'running')
        with self.assertRaises(requests.ReadTimeout):
            phone.call('POST',phone.path+'/act',{'op':'tap'})
        self.assertEqual(phone.http.request.call_count,3)


class Navigation(unittest.TestCase):
    def test_managed_boot_needs_home_before_any_dungeon_menu(self):
        r=Runs(1,require_home=True)
        for allowed in ('start','startup_retry','startup_timeout','dungeon'):
            self.assertTrue(r.allowed((allowed,{})))
        r.commit(('start',{}))
        for other in ('everyone','area','stage','grassland','results','level_energy','teammates'):
            self.assertFalse(r.allowed((other,{})))
        self.assertFalse(r.home_verified)
        r.commit(('dungeon',{}))
        self.assertTrue(r.home_verified)
        self.assertTrue(r.allowed(('everyone',{})))

    def test_startup_errors_are_bounded_and_spaced(self):
        r=Runs(2)
        retry=('startup_retry',{})
        timeout=('startup_timeout',{})
        self.assertEqual(r.retry_state(retry,0),'wait')
        self.assertEqual(r.retry_state(retry,21),'wait')
        self.assertEqual(r.retry_state(retry,22),'ready')
        r.commit(retry)
        self.assertIsNone(r.retry_state(None,23))
        self.assertEqual(r.retry_state(timeout,30),'wait')
        self.assertEqual(r.retry_state(timeout,74),'wait')
        self.assertEqual(r.retry_state(timeout,75),'ready')
        r.commit(timeout)
        self.assertEqual(r.retry_state(retry,77),'wait')
        self.assertEqual(r.retry_state(retry,84),'exhausted')
        r.commit(('dungeon',{}))
        self.assertIsNone(r.retry_state(retry,90))

    def test_visible_retry_needs_a_cooldown_but_does_not_block_forever(self):
        g=Gate()
        retry='startup_retry',dict(x=530,y=1332)
        self.assertFalse(g.update(None,.13,1,retry))
        self.assertTrue(g.update(None,.13,1.2,retry))
        self.assertFalse(g.update(None,.13,4,retry))
        self.assertTrue(g.update(None,.13,14,retry))
        other='grassland',dict(x=530,y=1332)
        self.assertFalse(g.update(None,.13,15,other))
        self.assertTrue(g.update(None,.13,15.2,other))
        self.assertFalse(g.update(None,.13,32,other))

    def test_retry_is_only_for_known_startup_failures(self):
        r=Runs(2)
        retry=('startup_retry',{})
        for _ in range(2):
            self.assertTrue(r.allowed(retry))
            r.commit(retry)
            r.commit(('start',{}))
        self.assertFalse(r.allowed(retry))
        r=Runs(2)
        r.commit(('dungeon',{}))
        self.assertFalse(r.allowed(retry))
        self.assertFalse(r.allowed(('start',{})))

    def test_dimmed_menu_and_missing_context(self):
        frame=Frame(np.zeros((1422,640,3),np.uint8),PACKAGE,1080,2400)
        image=frame.image
        rng=np.random.default_rng(371)
        boxes=[(90,120,110,36),(410,710,120,90),(139,340,210,44)]
        for x,y,w,h in boxes:
            image[y:y+h,x:x+w]=rng.integers(0,256,(h,w,3),dtype=np.uint8)
        with TemporaryDirectory() as folder:
            teach(image,boxes,Path(folder)/'grassland.npz',local=True)
            r=Route(folder)
            self.assertEqual(r.match(frame)[0],'grassland')
            self.assertIsNone(r.match(Frame(image//2,PACKAGE,1080,2400)))
            image[340:384]=0
            self.assertIsNone(r.match(frame))

    def test_do_not_finish_while_cards_animate(self):
        r=Runs(1)
        f=Frame(np.zeros((1200,540,3),np.uint8),PACKAGE,1080,2400)
        result=('results',{})
        self.assertFalse(r.ready(f,result,0))
        f.image[200:300]=255
        self.assertFalse(r.ready(f,result,2.5))
        self.assertFalse(r.ready(f,result,4))
        self.assertTrue(r.ready(f,result,4.8))
        r.ready(f,None,5.)
        self.assertFalse(r.ready(f,result,5.2))

    def test_two_runs_with_and_without_teammates(self):
        r=Runs(2)
        for i in range(2):
            entry=('grassland',{})
            self.assertTrue(r.allowed(entry))
            r.commit(entry)
            self.assertFalse(r.allowed(entry))
            self.assertFalse(r.allowed(('everyone',{})))
            r.commit(None)
            self.assertTrue(r.allowed(('level_energy',{})))
            r.commit(('level_energy',{}))
            r.commit(('results',{}))
            self.assertFalse(r.allowed(('results',{})))
            self.assertFalse(r.allowed(entry))
            if not i:
                self.assertFalse(r.returned(('teammates',{})))
                r.commit(('teammates',{}))
            self.assertEqual(r.finished,i)
            self.assertTrue(r.returned(('everyone',{})))
            self.assertFalse(r.returned(('everyone',{})))
        self.assertEqual(r.finished,2)
        self.assertFalse(r.allowed(entry))

    def test_unconfirmed_menu_retry_needs_two_new_frames(self):
        g=Gate()
        page='stage',dict(x=300,y=520)
        self.assertFalse(g.update(None,.2,0,page))
        self.assertTrue(g.update(None,.2,.1,page))
        g.unsent(None)
        self.assertFalse(g.update(None,.2,.3,page))
        self.assertTrue(g.update(None,.2,.4,page))
        self.assertFalse(g.update(None,.2,.5,page))

    def test_cancelled_board_keeps_initial_deadline(self):
        g=Gate()
        b=Board((5,6,8),(3,7,10,13),737,.94)
        self.assertFalse(g.update(b,.92,1))
        self.assertTrue(g.update(b,.92,1.1))
        g.unsent(b)
        self.assertFalse(g.update(b,.92,3.45))
        self.assertFalse(g.update(b,.92,3.7))
