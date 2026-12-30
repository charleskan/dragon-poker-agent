import time
from threading import Event
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock,patch

from drapo.device import Frame,PACKAGE
from drapo.vision import Board
from drapo.tactics import Situation
from drapo.runtime import analyze
from drapo.sp_turn import Turn,AbsoluteWatch,apply_sp


class SkillFlow(IsolatedAsyncioTestCase):
    def test_watch_needs_matching_card_and_banner_in_time(self):
        watch=AbsoluteWatch(2,1.)
        self.assertIsNone(watch.update(2.,banner=True,played_slot=3))
        self.assertEqual(watch.update(3.,banner=False,played_slot=2),'banner_seen')
        watch=AbsoluteWatch(2,1.)
        self.assertIsNone(watch.update(2.,banner=False,played_slot=2))
        self.assertEqual(watch.update(11.,banner=True),'expired')
        watch=AbsoluteWatch(1,1.)
        self.assertIsNone(watch.update(2.,banner=False,played_slot=1))
        self.assertEqual(watch.update(2.2,banner=True),'banner_seen')

    def setUp(self):
        self.phone=Mock(name='test')
        self.phone.act.side_effect=lambda a,frame: {'seq':frame.seq+1}
        self.events=[]
        self.stop=Event()
        self.reader=Mock()
        self.skills=Mock()
        self.skills.ticks.return_value=6
        self.skills.menu_visible.return_value=False
        self.skills.selection.return_value=dict(op='tap',x=10,y=20)
        self.state=Situation(cpu_only=True,sp_ready=True,
                             skills=('none','attack','unknown','unknown'))
        self.skills.stable.return_value=self.state
        self.skills.armed.return_value=True
        self.board=Board((7,8,9),(6,10,4,5),989,.94)
        self.new_hand=self.board
        self.kind='absolute'
        self.open_button=dict(op='tap',x=936,y=92)

    async def attempt(self):
        def frame(seq):
            return Frame(object(),PACKAGE,1080,2400,seq)
        async def fresh(phone,latest,number,initial,seq,board,reader,end,stop,**kw):
            if self.new_hand is None:return number+1,None
            active=self.new_hand if kw.get('redraw') else board
            return number+2,(frame(seq),frame(seq),active,time.monotonic())
        start=analyze(self.board,'mixed',1080,2400,self.state)
        self.turn=Turn(40,frame(10),self.board,start,time.monotonic())
        with patch('drapo.sp_turn.refresh_hand',side_effect=fresh):
            return await apply_sp(self.turn,self.kind,self.open_button,phone=self.phone,
                                  latest=object(),skills=self.skills,reader=self.reader,
                                  event=lambda **x:self.events.append(x['sp']),
                                  end=time.monotonic()+5,stop=self.stop)

    async def test_armed_in_order(self):
        self.assertTrue(await self.attempt())
        self.assertEqual(self.turn.frame.seq,12)
        self.assertEqual(self.events,['open','absolute','armed'])
        self.assertEqual(self.turn.taps,2)
        self.assertEqual(self.turn.info['pick']['slot'],2)
        self.assertEqual([call.kwargs['frame'].seq for call in self.phone.act.call_args_list],[10,11])

    async def test_live_sp_rechecks_each_tap_after_authorization(self):
        self.phone.live_guard = Event()

        def act(action, *, frame, before_input):
            with patch("drapo.sp_turn.time") as clock:
                clock.monotonic.return_value = self.turn.at + (.30 if frame.seq == stale else .01)
                before_input()
            return {"seq": frame.seq + 1}

        self.phone.act.side_effect = act
        for stale in (10, 11, None):
            self.phone.act.reset_mock()
            if stale is None:
                self.assertTrue(await self.attempt())
                self.assertEqual(self.turn.taps, 2)
            else:
                with self.assertRaisesRegex(RuntimeError, "expired before input"):
                    await self.attempt()
                self.assertEqual(self.turn.taps, stale - 10)
                self.assertEqual(self.turn.frame.seq, stale)
                self.assertEqual(self.phone.act.call_count, stale - 9)

    async def test_no_new_hand_no_dispatch(self):
        self.new_hand=None
        self.assertFalse(await self.attempt())
        self.assertEqual(self.turn.frame.seq,11)
        self.assertEqual(self.events,['open','menu_unconfirmed'])

    async def test_different_menu_or_changed_party(self):
        self.skills.selection.side_effect=[dict(op='tap',x=10,y=20),None]
        self.assertFalse(await self.attempt())
        self.assertEqual(self.events,['open','menu_unconfirmed'])
        self.skills.selection.side_effect=None
        self.skills.stable.return_value=Situation()
        self.events.clear()
        self.assertFalse(await self.attempt())
        self.assertEqual(self.events,['open','menu_unconfirmed'])

    async def test_tap_not_an_activation(self):
        self.skills.armed.return_value=False
        self.assertTrue(await self.attempt())
        self.assertEqual(self.events,['open','absolute','selection_unconfirmed'])

    async def test_redraw_recomputes_card_and_forbids_second_sp(self):
        self.kind='shuffle3'
        self.board=Board((7,8,9),(3,13,4,5),989,.94)
        self.new_hand=Board((7,8,9),(1,12,6,5),989,.95)
        self.assertTrue(await self.attempt())
        self.assertEqual(self.events,['open','shuffle3','redrawn'])
        self.assertEqual(self.turn.info['pick']['slot'],3)
        self.assertEqual(self.turn.info['action'],self.new_hand.swipe(3,1080,2400))
        self.assertTrue(self.turn.info['situation']['sp_used'])
        self.assertFalse(self.turn.info['prefer_absolute'])

    async def test_no_time_or_lost_ack(self):
        self.skills.ticks.return_value=4
        await self.attempt()
        self.phone.act.assert_not_called()
        self.skills.ticks.return_value=6
        self.phone.act.side_effect=[dict(seq=11),dict(seq=11)]
        with self.assertRaisesRegex(RuntimeError,'sequence'):
            await self.attempt()
        self.assertEqual(self.phone.act.call_count,2)
