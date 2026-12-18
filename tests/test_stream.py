import asyncio
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import time
import unittest
from unittest.mock import AsyncMock,Mock,patch
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.stream import Latest,process,as_frame,VideoLost,SessionGuard,refresh_hand,within_turn
from drapo.vision import Board

BLACK=np.zeros((1136,640,3),np.uint8)
FIRST=Frame(BLACK,PACKAGE,1080,2400,81)
BOARD=Board((5,6,8),(3,7,10,13),737,.97)
OTHER=Board((5,6,7),(3,7,10,13),737,.97)


class Delivery(unittest.IsolatedAsyncioTestCase):
    def test_late_foreground_needs_verified_timer_margin(self):
        self.assertTrue(within_turn(3.12,3.23,4))
        for bars in (None,0,1,2,3):
            self.assertFalse(within_turn(3.12,3.23,bars))
        self.assertTrue(within_turn(.8,1.2,None))
        self.assertFalse(within_turn(1.4,1.7,None))
        self.assertFalse(within_turn(.8,1.7,1))
        self.assertFalse(within_turn(3.7,3.8,7))
        self.assertFalse(within_turn(1.9,4.3,7))

    def test_session_stops_permanently_after_host_sleep(self):
        with patch('drapo.stream.time.monotonic',return_value=10.),patch(
                'drapo.stream.time.time',return_value=100.) as wall:
            guard=SessionGuard(Event(),480)
            self.assertFalse(guard.is_set())
            wall.return_value=1000.
            self.assertTrue(guard.is_set())
            wall.return_value=100.
            self.assertTrue(guard.is_set())

    async def test_latest_only_and_lag_cutoff(self):
        live=Latest()
        start=time.monotonic()
        def frame(pts):
            return SimpleNamespace(pts=pts,time_base=.001)
        live.put(frame(0),start)
        live.put(frame(20),start+.021)
        i,v,t=await live.get(0)
        self.assertEqual((i,v.pts),(2,20))
        live.put(frame(40),start+.7)
        self.assertEqual(live.dropped,1)
        self.assertEqual(live.number,2)
        live.close()
        with self.assertRaisesRegex(RuntimeError,'ended'):
            await live.get(2)

    async def test_never_reuses_aged_or_missing_frame(self):
        live=Latest()
        with self.assertRaises(asyncio.TimeoutError):
            await live.get(0,.01)
        live.put(SimpleNamespace(pts=None,time_base=None),time.monotonic()-1.)
        with self.assertRaisesRegex(RuntimeError,'stalled'):
            await live.get(0)

    async def test_rotated_frame_rejected(self):
        with self.assertRaisesRegex(RuntimeError,'geometry'):
            as_frame(SimpleNamespace(width=1600,height=720),1080,2400,1)


class FakeSource:
    def __init__(self):
        self.number=0
        self.dropped=0
    async def get(self,last,timeout):
        if self.number:
            await asyncio.sleep(.08)
        self.number+=1
        return self.number,object(),time.monotonic()


class StreamGuard(unittest.IsolatedAsyncioTestCase):
    async def test_finish_before_first_or_during_final_check(self):
        for before in (True,False):
            finish=Event()
            if before:finish.set()
            events=[]
            phone=Mock(path='/devices/mock',name='mock')
            def foreground(*args):
                finish.set()
                return {'data':{'foreground':True}}
            phone.call.side_effect=foreground
            item=('dungeon',dict(op='tap',x=4,y=6))
            args=SimpleNamespace(calibrated=SimpleNamespace(match=lambda f:item),
                finish_round=finish,report=lambda **e:events.append(e),launch=True,
                seconds=2,limit=5,idle=2,team='mixed',execute=True)
            with patch('drapo.stream.as_frame',return_value=FIRST),patch(
                    'drapo.vision.Reader',return_value=SimpleNamespace(
                        detail={'marker':.01},read=lambda im:None)):
                await process(phone,FakeSource(),FIRST,args,Event())
            self.assertEqual(events[0].get('stopped'),'finish_round')
            phone.act.assert_not_called()
            self.assertEqual(phone.call.call_count,int(not before))

    async def test_redraw_rejects_stale_cards_and_requires_two_new_frames(self):
        phone=Mock(path='/devices/test')
        phone.call.return_value={'data':{'foreground':True}}
        redrawn=Board(BOARD.field,(1,10,4,5),737,.92)
        changed=Board(BOARD.field,(1,10,9,5),737,.92)
        reader=Mock()
        def screen(_,w,h,seq):
            return Frame(BLACK,PACKAGE,w,h,seq)
        async def test(boards,accept=None):
            reader.read.side_effect=boards
            return await refresh_hand(phone,FakeSource(),0,FIRST,83,BOARD,reader,
                                      time.monotonic()+2,Event(),redraw=True,accept=accept)
        with patch('drapo.stream.as_frame',side_effect=screen):
            n,fresh=await test([BOARD,None,redrawn,redrawn])
            self.assertEqual((n,fresh[1].seq,fresh[2]),(4,83,redrawn))
            self.assertIsNone((await test([redrawn,changed]))[1])
            self.assertIsNone((await test([BOARD,OTHER]))[1])
            n,fresh=await test([redrawn]*3,Mock(side_effect=[False,True,True]))
            self.assertEqual((n,fresh[2]),(3,redrawn))
        phone.act.assert_not_called()

    async def test_sp_refresh_needs_matching_hand_and_new_sequence(self):
        phone=Mock(path='/devices/test')
        phone.call.return_value={'data':{'foreground':True}}
        def screen(_,w,h,seq):
            return Frame(BLACK,PACKAGE,w,h,seq)
        with patch('drapo.stream.as_frame',side_effect=screen):
            reader=Mock()
            reader.read.return_value=BOARD
            _,fresh=await refresh_hand(phone,FakeSource(),0,FIRST,82,BOARD,
                                       reader,time.monotonic()+2,Event())
            self.assertEqual((fresh[0].seq,fresh[1].seq,fresh[2]),(82,82,BOARD))
            reader.read.side_effect=[BOARD,OTHER]
            _,changed=await refresh_hand(phone,FakeSource(),0,FIRST,82,BOARD,
                                         reader,time.monotonic()+2,Event())
            self.assertIsNone(changed)
            _,expired=await refresh_hand(phone,FakeSource(),0,FIRST,82,BOARD,
                                         reader,time.monotonic()-.1,Event())
            self.assertIsNone(expired)
            self.assertEqual(phone.call.call_count,2)
            phone.act.assert_not_called()

    async def test_sp_refresh_remembers_latest_hand_before_reader_failure(self):
        phone = Mock(path='/devices/test', screen_log=Mock())
        phone.call.return_value = {'data': {'foreground': True}}
        second = Frame(BLACK.copy(), PACKAGE, 1080, 2400, 82)
        reader = Mock()
        reader.read.side_effect = [BOARD, RuntimeError('reader failed')]
        with patch('drapo.stream.as_frame', side_effect=[FIRST, second]):
            with self.assertRaisesRegex(RuntimeError, 'reader failed'):
                await refresh_hand(phone, FakeSource(), 0, FIRST, 82, BOARD,
                                   reader, time.monotonic()+2, Event())
        image, phase = phone.screen_log.remember.call_args.args
        self.assertIs(image, second.image)
        self.assertEqual(phase, 'battle')
        phone.call.assert_called_once()
        phone.act.assert_not_called()

    async def test_managed_boot_never_plays_before_home_check(self):
        args=SimpleNamespace(route=Path('tests/no_route'),seconds=1,limit=1,idle=1,
                             team='mixed',execute=True,grassland=True,launch=True)
        phone=Mock(path='/devices/mock')
        phone.name='mock'
        phone.call.return_value={'data':{'foreground':True}}
        stop=Event()
        source=FakeSource()
        def read(_):
            if source.number>=4:stop.set()
            return BOARD
        reader=SimpleNamespace(detail={'marker':.92},read=read)
        with patch('drapo.stream.as_frame',return_value=FIRST),patch('drapo.vision.Reader',return_value=reader),redirect_stdout(StringIO()):
            await process(phone,source,FIRST,args,stop)
        phone.act.assert_not_called()

    async def exercise(self,boards,live=True,front=True,seq=82):
        args=SimpleNamespace(route=Path('tests/no_route'),seconds=1,limit=1,idle=1,
                             team='mixed',execute=live)
        stop=Event()
        self.phone=Mock(path='/devices/mock')
        self.phone.name='mock'
        self.phone.call.return_value={'data':{'foreground':front}}
        self.phone.act.return_value={'seq':seq}
        source=FakeSource()
        def read(_):
            if len(boards)==1 and boards[-1]!=BOARD:
                stop.set()
            return boards.pop(0)
        reader=SimpleNamespace(detail={'marker':.92},read=read)
        with patch('drapo.stream.as_frame',return_value=FIRST),patch('drapo.vision.Reader',return_value=reader),redirect_stdout(StringIO()):
            await process(self.phone,source,FIRST,args,stop)
        return source.number

    async def test_observe_only(self):
        self.assertEqual(await self.exercise([BOARD,BOARD],live=False),2)
        self.phone.act.assert_not_called()

    async def test_confirm_latest_and_use_sequence(self):
        self.assertEqual(await self.exercise([BOARD]*3),3)
        self.phone.act.assert_called_once_with(BOARD.swipe(2,1080,2400),frame=FIRST)

    async def test_changed_after_foreground_check(self):
        await self.exercise([BOARD,BOARD,OTHER])
        self.phone.act.assert_not_called()

    async def test_lose_foreground(self):
        with self.assertRaisesRegex(RuntimeError,'foreground'):
            await self.exercise([BOARD,BOARD],front=False)
        self.phone.act.assert_not_called()

    async def test_lost_ack_aborts_instead_of_retrying(self):
        with self.assertRaisesRegex(RuntimeError,'sequence'):
            await self.exercise([BOARD]*3,seq=81)
        self.phone.act.assert_called_once()

    async def test_reconnect_never_repeats_the_same_card(self):
        args=SimpleNamespace(route=Path('tests/no_route'),seconds=9,limit=2,idle=8,
                             team='mixed',execute=True)
        stop=Event()
        phone=Mock(path='/devices/mock')
        phone.name='mock'
        phone.call.return_value={'data':{'foreground':True}}
        phone.act.return_value={'seq':82}
        class Lost(FakeSource):
            async def get(self,last,timeout):
                if self.number==3:
                    raise VideoLost('video dropped')
                return await super().get(last,timeout)
        class Back(FakeSource):
            async def get(self,last,timeout):
                if self.number>=3:
                    stop.set()
                return await super().get(last,timeout)
        reopen=AsyncMock(return_value=Back())
        reader=SimpleNamespace(detail={'marker':.92},read=lambda _:BOARD)
        with patch('drapo.stream.as_frame',return_value=FIRST),patch('drapo.vision.Reader',return_value=reader),redirect_stdout(StringIO()):
            await process(phone,Lost(),FIRST,args,stop,reopen=reopen)
        reopen.assert_awaited_once()
        phone.act.assert_called_once()

    async def test_cancelled_confirmation_requires_two_more_frames(self):
        self.assertEqual(await self.exercise([BOARD,BOARD,OTHER,BOARD,BOARD,BOARD]),6)
        self.phone.act.assert_called_once()
