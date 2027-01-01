import asyncio
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import time
import unittest
from unittest.mock import AsyncMock,MagicMock,Mock,patch
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.stream import Latest,process,as_frame,VideoLost,SessionGuard,refresh_hand,within_turn,_FirstBoard,run_live
from drapo.vision import Board

BLACK=np.zeros((1136,640,3),np.uint8)
FIRST=Frame(BLACK,PACKAGE,1080,2400,81)
BOARD=Board((5,6,8),(3,7,10,13),737,.97)
OTHER=Board((5,6,7),(3,7,10,13),737,.97)


class Delivery(unittest.IsolatedAsyncioTestCase):
    async def test_live_source_checks_identity_and_never_reopens_or_falls_back(self):
        phone, source = Mock(), MagicMock()
        phone.observe.return_value = FIRST
        args = SimpleNamespace(seconds=630, launch=False, identity=Mock(), live_source=source)
        with patch("drapo.stream.connect") as connect, patch("drapo.stream.process", new_callable=AsyncMock) as play:
            args.identity.owns.return_value = False
            with self.assertRaises(RuntimeError):
                await run_live(phone, args, Event())
            source.__aenter__.assert_not_awaited()
            args.identity.owns.return_value = True
            play.side_effect = VideoLost()
            with self.assertRaises(VideoLost):
                await run_live(phone, args, Event())
            self.assertIsNone(args.live_source)
            source.__aenter__.assert_awaited_once()
            source.__aexit__.assert_awaited_once()
            self.assertIs(play.await_args.args[1], source.__aenter__.return_value)
            self.assertIsNone(play.await_args.kwargs["reopen"])
            with self.assertRaises(RuntimeError):
                await run_live(phone, args, Event())
            play.assert_awaited_once()
            connect.assert_not_called()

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
    def test_field_confirmation_needs_an_additional_matching_rank(self):
        from drapo.stream import _PendingPlay
        from drapo.vision import Reader, CONFIRMATION_STAGES
        reader = Reader.__new__(Reader)
        reader.detail = {}
        board = Board((2, 3, 4), (11, 10, 6, 3), 737, .97)
        play = _PendingPlay(board, 4, None, 0.)
        for fourth, expected in ((8, False), (3, True)):
            reader.rank = Mock(side_effect=[(r, .9, .1) for r in (11, 10, 6, 2, 4, 5, 6, 7, 2, 3, 4, fourth)])
            self.assertIs(play.played(reader, BLACK), expected)
            if not expected:
                self.assertFalse(play.played(reader, np.full_like(BLACK, 255)))
                self.assertEqual(CONFIRMATION_STAGES[play.stage-1], "selected_rank_shortfall")
            self.assertEqual(play.stages, [1, 0, 0, 1])

    def test_first_board_measures_only_continuous_hand(self):
        row = {}
        first = _FirstBoard(row, BOARD, 2, 10., 10.05, 10.25)
        first.checked(False)
        self.assertEqual(row, dict(first_board_samples=1, first_observed_ms=200, first_board_elapsed_ms=250))
        self.assertIs(first.advance(BOARD, 2, 10.3), first)
        first.checked(True)
        first.acknowledged(OTHER)
        self.assertEqual((row["first_next_ms"], row["first_ready"], row["first_sent"]), (300, 1, 0))
        first.acknowledged(BOARD)
        self.assertEqual(row["first_sent"], 1)
        for board, epoch in ((BOARD, 3), (OTHER, 2), (None, 2)):
            row = {}
            first = _FirstBoard(row, BOARD, 2, 10., 10.05, 13.)
            self.assertIsNone(first.advance(board, epoch, 13.1))
            self.assertEqual(row["first_next_ms"], 3100)
            self.assertNotIn("first_ready", row)
            self.assertNotIn("first_sent", row)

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

    async def live_card(self, delay, *, then=None, fault=None):
        from drapo.semantic import Router

        phone = Mock(path="/devices/mock", live_guard=SimpleNamespace(ended=Event()), sequence=FIRST.seq)
        phone.call.return_value = {"data": {"foreground": True}}
        source, stop, log, attempts = FakeSource(), Event(), Mock(counts={}), []
        source.now = 10.
        moved = Board(BOARD.field, BOARD.hand, BOARD.y + 20, .97)

        async def get(last, timeout):
            self.assertEqual(last, source.number)
            source.number += 1
            source.now += .1
            return source.number, object(), source.now

        def act(action, *, frame, before_input):
            self.assertEqual((frame.captured, frame.seq), (source.now, FIRST.seq))
            attempts.append(source.number)
            source.now += then if then is not None and len(attempts) > 1 else delay
            if fault == "denied":
                raise RuntimeError("Live video input not authorized")
            if fault == "stop":
                stop.set()
            if fault == "ended":
                phone.live_guard.ended.set()
            before_input()
            phone.sequence += 1
            if fault == "ack":
                raise RuntimeError("Live action expired before input")
            return {"seq": phone.sequence}

        source.get = get
        phone.act.side_effect = act
        route = Mock(steps=(), agent_navigation=False)
        args = SimpleNamespace(calibrated=route, visual_route=route, router=Router(), identity=Mock(), screen_log=log,
                               seconds=4, limit=1, idle=4, team="mixed", execute=True, report=Mock())
        reader = Mock(detail={"marker": .92})
        reader.read.side_effect = lambda _: moved if then and source.number > 3 else BOARD
        with (patch("drapo.stream.time", SimpleNamespace(monotonic=lambda: source.now)),
              patch("drapo.stream.as_frame", return_value=FIRST), patch("drapo.vision.Reader", return_value=reader)):
            if fault:
                with self.assertRaisesRegex(RuntimeError, "not authorized" if fault == "denied" else "expired before input"):
                    await process(phone, source, FIRST, args, stop)
            else:
                await process(phone, source, FIRST, args, stop)
        if then:
            self.assertEqual(phone.act.call_args.args[0], moved.swipe(2, 1080, 2400))
        summary = args.report.call_args.kwargs
        self.assertEqual(summary["confirmed_cards"], 0)
        return attempts, phone.sequence - FIRST.seq, summary["actions"], log.counts.get("live_hand_expired", 0)

    async def test_live_card_rechecks_age_after_successful_authorization(self):
        self.assertEqual(await self.live_card(.01), ([3], 1, 1, 0))
        self.assertEqual(await self.live_card(.36, then=.01), ([3, 6], 1, 1, 1))
        self.assertEqual(await self.live_card(.36), ([3, 6, 9, 12], 0, 0, 4))

    async def test_live_card_never_rearms_after_stop_revocation_or_unknown_ack(self):
        for fault in ("stop", "ended", "denied", "ack"):
            with self.subTest(fault=fault):
                ack = fault == "ack"
                self.assertEqual(await self.live_card(.01 if ack else .36, fault=fault), ([3], int(ack), 0, 0))

    async def play_sequence(self, *samples, ticks=None, setup=None, played=None):
        from drapo.semantic import Router
        from portal.plays import PlayTrace, safe_plays

        source, stop = FakeSource(), Event()
        source.now = 10.
        frames = iter(samples)
        reader = Mock(detail={})
        reader.played.side_effect = played
        log = Mock(counts={})
        route = Mock(steps=(), agent_navigation=False)
        route.ready.return_value = False
        route.match.return_value = None
        phone = Mock(path="/devices/mock")
        phone.call.return_value = {"data": {"foreground": True}}
        phone.act.side_effect = lambda action, frame: {"seq": frame.seq + 1}
        events, detail, trace = [], {}, PlayTrace(0, 0)
        skills = Mock()
        skills.ticks.side_effect = lambda *_: ticks[source.number - 1]

        async def get(last, timeout):
            sample = next(frames, stop)
            if sample is stop:
                stop.set()
                raise VideoLost()
            if sample is VideoLost:
                raise VideoLost()
            if sample == "gap_hand":
                source.now += .5
                sample = BOARD
            if sample == "foreign_hand":
                phone.sequence += 1
                sample = BOARD
            source.now += 10.1 if sample == "timeout" else .1
            source.number += 1
            captured = source.now
            if sample == "stale_hand":
                source.now += .4
                sample = BOARD
            board = sample if isinstance(sample, Board) else None
            reader.read.return_value = board
            reader.detail = {"marker": .92 if board or sample == "marker" else .1}
            reader.played.return_value = sample == "seen"
            return source.number, object(), captured

        def report(**event):
            events.append(event)
            trace.record(detail, event)

        source.get = get
        args = SimpleNamespace(calibrated=route, visual_route=route, router=Router(), identity=Mock(), screen_log=log,
                               seconds=30, idle=30, limit=8, team="mixed", execute=True, report=report,
                               grassland=ticks is not None)
        reopen = AsyncMock(return_value=source)
        images = setup(args, phone, reopen, skills) if setup else None

        def frame(_, w, h, seq):
            return Frame(next(images) if images is not None else BLACK, PACKAGE, w, h, seq)

        with (patch("drapo.stream.time", SimpleNamespace(monotonic=lambda: source.now)),
              patch("drapo.stream.as_frame", side_effect=frame),
              patch("drapo.skills.SkillReader", return_value=skills),
              patch("drapo.vision.Reader", return_value=reader)):
            await process(phone, source, FIRST, args, stop, reopen=reopen)
        rows = safe_plays(detail["plays"])
        self.assertEqual(phone.act.call_count, len(rows))
        self.assertEqual(events[-1]["confirmed_cards"], sum(r["outcome"] == "seen_on_field" for r in rows))
        return rows, log.counts.get("same_hand_blocked", 0)

    def test_caption_stats_keep_the_first_reason_and_distinguish_unchecked_from_not_ready(self):
        from drapo.stream import _CaptionStats

        for reason, board, pending in (("assist", None, False), ("pending", BOARD, True),
                                       ("board_unknown", Board((), (3, 0, 10, 13), 737, .97), False)):
            row = {}
            stats = _CaptionStats(row, BOARD.hand)
            stats.checked(True)
            stats.close(board, pending)
            stats.close(BOARD)
            stats.checked(None)
            self.assertEqual(row, {"caption_close_" + reason: 1})
            stats.checked(False)
            self.assertEqual(row["caption_board_checked"], 1)
            self.assertNotIn("caption_board_ready", row)
            stats.checked(True)
            stats.checked(False)
            self.assertEqual(row["caption_board_ready"], 1)

    async def test_caption_stats_use_the_verified_hand_before_the_gate(self):
        from portal.menu_session import MenuSession

        changed = Board(BOARD.field, (1, 7, 10, 13), BOARD.y, .97)
        for board, traced, runs, reason in ((OTHER, True, 1, "board_same"), (changed, True, 1, "board_changed"),
                                            ("stale_hand", True, 1, None), (BOARD, False, 1, None), (BOARD, True, 2, None)):
            row = {}

            def setup(args, phone, reopen, skills):
                args.runs = runs
                args.pool_guard = True
                args.screen_log = phone.screen_log = Mock(trace_selection=traced, review_outcome=True, round="1", counts={})
                args.screen_log.start_caption_stats.return_value = row
                phone.sequence = 82
                route = args.visual_route
                route.agent_navigation, route.menu_session, route.loss_return = True, MenuSession(), False

            with self.subTest(board=board, traced=traced, runs=runs), patch.dict("sys.modules", {"portal.settlement": Mock()}):
                plays, _ = await self.play_sequence(BOARD, BOARD, BOARD, "seen", board, setup=setup)
                self.assertEqual([p["outcome"] for p in plays], ["seen_on_field"])
                expected = {"caption_close_" + reason: 1, "caption_board_checked": 1} if reason else {}
                if reason == "board_changed":
                    expected["caption_hand_changed"] = 1
                self.assertEqual(row, expected)

    def test_caption_counts_only_adjacent_gate_results_for_changed_hands(self):
        from drapo.runtime import Gate
        from drapo.stream import _CaptionStats
        from drapo.window import FrameWindow

        row, gate, window = {}, Gate(), FrameWindow()
        stats = _CaptionStats(row, (1, 7, 10, 13))

        def sample(at, board=BOARD, *, connection=0, seq=1, blocked=False):
            self.assertTrue(window.push(BLACK, at=at, received=at, number=window.last_number + 1,
                                        sequence=seq, cue="hand"))
            accepted = gate.update(board, .92, at)
            stats.observe_gate(board, window, connection, gate.board_rejection, accepted, accepted and not blocked)

        sample(1, Board((), (3, 0, 10, 13), BOARD.y, .97))
        sample(1.1, OTHER)
        sample(1.2)
        sample(1.3)
        sample(1.4)
        self.assertEqual(row, dict(caption_hand_changed=4, caption_hand_ready=1, caption_hand_locked=1))
        sample(1.5, seq=2)
        sample(2.2, seq=2)
        sample(2.3, connection=1, seq=2)
        self.assertEqual(row, dict(caption_hand_changed=6, caption_hand_ready=1, caption_hand_locked=1))
        stats = _CaptionStats(row, (2, 7, 10, 13), 1)
        gate = Gate()
        gate.since = 0.
        sample(3, connection=1, seq=2)
        sample(3.1, connection=1, seq=2)
        gate = Gate()
        sample(3.2, connection=1, seq=2)
        sample(3.3, connection=1, seq=2, blocked=True)
        self.assertEqual(row, dict(caption_hand_changed=10, caption_hand_ready=1, caption_hand_locked=1,
                                   caption_hand_late=1, caption_hand_blocked=1))
        row["caption_hand_changed"] = 1024
        sample(3.4, connection=1, seq=2)
        self.assertEqual((row["caption_hand_changed"], row["caption_hand_locked"]), (1024, 1))

    async def test_verified_deal_restarts_only_the_first_changed_hand_after_a_natural_unlock(self):
        from drapo.tactics import Situation
        from portal.menu_session import MenuSession

        changed = Board(BOARD.field, (1, 7, 10, 13), BOARD.y, .97)
        partial = Board(changed.field, changed.hand, changed.y, .97, (1, 2, 3))
        old = (BOARD, BOARD, BOARD, "seen")
        marker = ("marker",) * 29
        fresh = (changed, changed, changed, "seen")
        for case, transition, hand, resets in (
            ("ok", (None,), fresh, 1),
            ("locked", (), fresh, 0),
            ("same", (None,), (OTHER, *fresh), 0),
            ("partial", (None,), (partial, *fresh), 0),
            ("stale", (None,), ("stale_hand", "marker", *fresh), 0),
            ("foreign", (None,), fresh, 0),
            ("reopen", (None,), (VideoLost, "marker", *fresh), 0),
            ("lost_second", (None,), (changed, "stale_hand", *fresh), 1),
            ("changed_again", (None,), (changed, BOARD, *fresh), 1),
            ("unsent", (None,), (changed, changed, BOARD, *fresh), 1),
            ("low_first", (None,), fresh, 0),
            ("low_second", (None,), fresh, 1),
            ("low_commit", (None,), fresh, 1),
            ("shifted_timer", (None,), fresh, 1),
            ("unverified", (None,), fresh, 0),
        ):
            counts, callbacks = {}, []

            def setup(args, phone, reopen, skills):
                args.pool_guard = True
                args.screen_log = phone.screen_log = Mock(trace_selection=True, review_outcome=True, round="1", counts=counts)
                route = args.visual_route
                route.agent_navigation, route.menu_session, route.loss_return = True, MenuSession(), False
                skills.stable.return_value = skills.read.return_value = Situation()
                skills.marker_ticks.side_effect = (None, None, 0) if case == "shifted_timer" else None
                skills.marker_ticks.return_value = None

                def act(action, frame, before_input=None):
                    if before_input:
                        before_input()
                        callbacks.append(frame.seq)
                    phone.sequence = frame.seq + 1 + int(case == "foreign")
                    return {"seq": frame.seq + 1}

                phone.act.side_effect = act

            first = old if case != "unverified" else (*old[:3], None)
            samples = (*first, *transition, *marker, *hand)
            ticks = [None] * len(samples)
            if case.startswith("low_"):
                ticks[{"low_first": -4, "low_second": -3, "low_commit": -2}[case]] = 1
            with self.subTest(case=case), patch.dict("sys.modules", {"portal.settlement": Mock()}):
                plays, _ = await self.play_sequence(*samples, ticks=ticks, setup=setup)
                sent = int(case == "ok")
                self.assertEqual(len(plays), 1 + sent)
                self.assertEqual(callbacks, [82] if sent else [])
                self.assertEqual(tuple(counts.get(k, 0) for k in ("deal_reset", "deal_sent", "deal_verified")),
                                 (resets, sent, sent))

    def test_verified_deal_never_renews_marker_or_rearms_after_unsent(self):
        from drapo.runtime import Gate

        gate = Gate()
        gate.update(None, .92, 1.)
        self.assertFalse(gate.update(BOARD, .92, 4., verified_deal=True))
        self.assertTrue(gate.update(BOARD, .92, 4.2, verified_deal=True))
        self.assertEqual((gate.since, gate.deal_at), (1., 4.))
        gate.unsent(BOARD)
        self.assertFalse(gate.update(BOARD, .92, 4.3, verified_deal=True))
        self.assertFalse(gate.update(BOARD, .92, 4.4, verified_deal=True))
        self.assertEqual((gate.since, gate.deal_at, gate.board_rejection), (1., None, "late"))

    async def test_gap_ticket_only_for_the_same_verified_hand_on_the_first_reopen(self):
        from portal.menu_session import MenuSession

        for case in ("ok", "pending", "timeout", "new_hand", "extra", "conflict", "before", "after", "type",
                     "ticket", "stale_hand"):
            log = Mock(trace_selection=True, review_outcome=True, round="1", counts={})
            log.gap_ticket.return_value = 82. if case == "ticket" else 82

            def setup(args, phone, reopen, skills):
                self.phone = phone
                args.pool_guard = True
                args.screen_log = phone.screen_log = log
                route = args.visual_route
                route.agent_navigation, route.menu_session, route.loss_return = True, MenuSession(), case == "conflict"

                def act(action, frame):
                    seq = frame.seq + (2 if case == "extra" else 1)
                    phone.sequence = seq + int(case == "before")
                    return {"seq": seq}

                def restart():
                    if case == "after":
                        phone.sequence += 1
                    if case == "type":
                        phone.sequence = float(phone.sequence)
                    return reopen.return_value

                phone.act.side_effect = act
                reopen.side_effect = restart

            last = {"pending": (None,), "timeout": ("timeout",), "new_hand": ("seen", BOARD)}.get(case, ("seen",))
            with self.subTest(case=case), patch.dict("sys.modules", {"portal.settlement": Mock()}):
                first = "stale_hand" if case == "stale_hand" else None
                await self.play_sequence(BOARD, BOARD, BOARD, *last, VideoLost, first, VideoLost, None, setup=setup)
                self.phone.observe.assert_not_called()
                self.phone.act.assert_called_once()
                if case in ("ok", "after", "type", "ticket", "stale_hand"):
                    log.gap_ticket.assert_called_once_with(82, 0)
                else:
                    log.gap_ticket.assert_not_called()
                if case in ("ok", "stale_hand"):
                    log.resume_gap.assert_called_once_with(82, 1)
                    calls = [c[0] for c in log.method_calls if c[0] in ("gap_ticket", "resume_gap")
                             or c[0] in ("observe_clear", "remember") and c.args[0] is None]
                    self.assertEqual(calls[:4], ["gap_ticket", "observe_clear", "remember", "resume_gap"])
                    self.assertEqual(sum(c.kwargs["played"] for c in log.observe_clear.call_args_list), 1)
                    if case == "stale_hand":
                        log.discard_gap.assert_called_once_with()
                        self.assertEqual(log.counts["nav_window_rejected"], 1)
                    else:
                        log.discard_gap.assert_not_called()
                else:
                    log.resume_gap.assert_not_called()

    async def test_changed_rank_invalidates_the_last_verified_pair_even_on_rejected_frames(self):
        from portal.menu_session import MenuSession

        changed = Board(BOARD.field, (1, 7, 10, 13), BOARD.y, .97)
        partial = Board(BOARD.field, (3, 0, 10, 13), BOARD.y, .97)
        for gap in ((), (VideoLost,)):
            for prior, sample, invalid in ((BOARD, OTHER, False), (BOARD, partial, False),
                                           (BOARD, "stale_hand", False), (changed, "stale_hand", True),
                                           (BOARD, changed, True)):
                log = Mock(trace_selection=True, review_outcome=True, round="1", counts={})
                log.gap_ticket.return_value = 82

                def setup(args, phone, reopen, skills):
                    args.pool_guard = True
                    args.screen_log = phone.screen_log = log
                    phone.sequence = 82
                    route = args.visual_route
                    route.agent_navigation, route.menu_session, route.loss_return = True, MenuSession(), False

                with (self.subTest(gap=gap, prior=prior, sample=sample),
                      patch.dict("sys.modules", {"portal.settlement": Mock()})):
                    await self.play_sequence(prior, prior, prior, "seen", *gap, sample, setup=setup)
                    self.assertEqual(log.invalidate_pair.call_count, int(invalid))
                    self.assertEqual(sum(c.kwargs["played"] for c in log.observe_clear.call_args_list), 1)
                    if gap:
                        log.resume_gap.assert_called_once_with(82, 1)
                    if sample == "stale_hand":
                        self.assertEqual(log.counts["nav_window_rejected"], 1)

    async def test_marker_probe_requires_two_independent_frames_and_an_ack(self):
        from drapo.tactics import Situation
        from drapo.vision import hand_motion
        from portal.menu_session import MenuSession

        cue = Board(BOARD.field, BOARD.hand, 1013, .97)
        commit = Board(cue.field, cue.hand, 1014, .97)
        first = np.zeros((1200, 540, 3), np.uint8)
        last = np.full_like(first, 22)
        extra_frame = np.full_like(first, 88)
        labels = ("unknown", "attack", "fusion", "unknown")
        for case in ("ok", "duplicate", "shift", "untraced", "missing", "error", "motion_error", "reset", "unconfirmed"):
            calls = []

            def setup(args, phone, reopen, skills):
                args.pool_guard = True
                phone.screen_log = args.screen_log
                args.screen_log.trace_selection = case != "untraced"
                args.screen_log.round = "1"
                args.visual_route.agent_navigation = True
                args.visual_route.menu_session = MenuSession()
                skills.stable.return_value = Situation()
                skills.read.return_value = Situation(sp_ready=case == "shift")
                phone.sequence = FIRST.seq

                def act(action, frame):
                    if case != "unconfirmed":
                        phone.sequence += 1
                    if case == "reset":
                        args.router.window.reset()
                    return {"seq": phone.sequence}

                def probe(image, board):
                    calls.append((phone.sequence, image is first, board.y))
                    if image is first:
                        return 6, True, labels
                    if case == "error":
                        raise ValueError
                    return None if case == "missing" else (None, False, labels)

                phone.act.side_effect = act
                skills.marker_probe.side_effect = probe
                return iter((BLACK, first, first if case == "duplicate" else last, extra_frame))

            with (self.subTest(case=case), patch.dict("sys.modules", {"portal.settlement": Mock()}),
                  patch("drapo.vision.hand_motion", wraps=hand_motion) as motion):
                if case == "motion_error":
                    motion.side_effect = ValueError
                extra = (Board(cue.field, cue.hand, 1022, .97),) if case == "shift" else ()
                play = self.play_sequence(cue, cue, commit, *extra, ticks=(None, None, 4, None), setup=setup)
                if case == "unconfirmed":
                    with self.assertRaisesRegex(RuntimeError, "sequence"):
                        await play
                    self.assertFalse(calls)
                    motion.assert_not_called()
                    continue
                rows, _ = await play
                row, = rows
                skipped = case in ("duplicate", "shift", "untraced")
                self.assertEqual(calls, [] if skipped else [(82, True, 1013), (82, False, 1014)])
                if case in ("duplicate", "untraced", "motion_error", "reset"):
                    self.assertNotIn("hand_motion", row)
                else:
                    self.assertEqual(row["hand_motion"], [66, 66] if case == "shift" else [22, 22])
                self.assertEqual(row["skills"], ["unknown"] * 4)
                if case in ("ok", "motion_error", "reset"):
                    self.assertEqual(row["marker_probe"], [dict(ticks=6, cpu_only=True, skills=list(labels)),
                                                           dict(ticks=None, cpu_only=False, skills=list(labels))])
                else:
                    self.assertNotIn("marker_probe", row)

    async def test_marker_after_never_expires_a_play_or_resumes_across_a_change(self):
        from drapo.tactics import Situation
        from portal.menu_session import MenuSession

        same, changed = BOARD, OTHER
        image = np.zeros((1200, 540, 3), np.uint8)
        for baseline, tail, expected in (
            (5, ("seen",), []),
            (None, ("seen",), []),
            (None, (same, "seen"), [[100, 6]]),
            (None, ("stale_hand", same, "seen"), []),
            (None, ("foreign_hand", same, "seen"), []),
            (None, (same, "gap_hand", same, "seen"), [[100, 6]]),
            (5, (same, same, "seen"), [[100, 0]]),
            (5, (same, "stale_hand", same, "seen"), [[100, 0]]),
            (5, (same, changed, *([same] * 7), "timeout"), [[100, 0]]),
            (5, (same, VideoLost, *([same] * 7), "seen"), [[100, 0]]),
        ):
            counter = Mock(return_value=6 if baseline is None else 0)

            def setup(args, phone, reopen, skills):
                args.pool_guard = args.screen_log.trace_selection = True
                phone.sequence, phone.screen_log = FIRST.seq + 1, args.screen_log
                args.screen_log.round = "1"
                args.visual_route.agent_navigation = True
                args.visual_route.menu_session = MenuSession()
                skills.stable.return_value = skills.read.return_value = Situation()
                skills.marker_probe.side_effect = [(t, False, ("unknown",)*4) for t in (None, baseline)]
                skills.marker_ticks = counter
                return iter((BLACK, image.copy(), image, *([image] * len(tail))))

            with self.subTest(tail=tail), patch.dict("sys.modules", {"portal.settlement": Mock()}):
                rows, _ = await self.play_sequence(same, same, same, *tail, ticks=(None,)*(3+len(tail)), setup=setup)
                row, = rows
                self.assertEqual(row["outcome"], "seen_on_field" if tail[-1] == "seen" else "unverified")
                self.assertEqual(row["tick_samples"], 0)
                self.assertEqual(row["marker_after"], expected)
                self.assertEqual(counter.call_count, len(expected))

    async def test_hand_after_survives_only_the_same_board_in_the_same_window(self):
        from unittest.mock import DEFAULT
        from portal.menu_session import MenuSession

        def played(*args, observation=None):
            if observation is not None:
                observation.update(slot="unknown", others=True, field=False)
            return DEFAULT

        interrupted = (OTHER, Board(BOARD.field, (4, 7, 10, 13), BOARD.y, .97),
                       Board(BOARD.field, BOARD.hand, BOARD.y, .97, (1, 3, 4)),
                       Board(BOARD.field, BOARD.hand, BOARD.y + 9, .97),
                       "stale_hand", "gap_hand", "foreign_hand", VideoLost)
        same = (BOARD,) * 5
        for tail, times, returned in (
            (("seen",), [100], None), ((BOARD, "seen"), [200], None), ((None, BOARD, "timeout"), [100], 200),
            ((OTHER, "seen"), [], None), (("stale_hand", "seen"), [], None), ((VideoLost, "seen"), [], None),
            (("gap_hand", "seen"), [700], None),
            ((None, *same, None, *same, "seen"), [100, 700, 1300], 200),
            ((BOARD, None, BOARD, BOARD, "seen"), [200], 300),
            *(((None, change, *same, "seen"), [100], None) for change in interrupted),
        ):
            def setup(args, phone, reopen, skills):
                args.pool_guard = args.screen_log.trace_selection = True
                phone.sequence, phone.screen_log = FIRST.seq + 1, args.screen_log
                args.screen_log.round = "1"
                args.visual_route.agent_navigation = True
                args.visual_route.menu_session = MenuSession()
                return iter((BLACK, BLACK.copy(), BLACK, *([BLACK] * len(tail))))

            with self.subTest(tail=tail), patch.dict("sys.modules", {"portal.settlement": Mock()}):
                rows, _ = await self.play_sequence(BOARD, BOARD, BOARD, *tail, setup=setup, played=played)
                row, = rows
                self.assertEqual(row["outcome"], "seen_on_field" if tail[-1] == "seen" else "unverified")
                self.assertNotIn("marker_after", row)
                self.assertEqual(row["hand_after"], [[ms, "unknown", True, False] for ms in times])
                self.assertEqual(row.get("first_return_ms"), returned)

    def test_hand_after_bounds_even_failed_reads_without_skipping_confirmation(self):
        from drapo.stream import _PendingPlay

        play = _PendingPlay(BOARD, 2, None, 10.)
        play.tick_stats["hand_after"] = []
        reader = Mock(detail={})
        reader.played.return_value = False
        for at in (10., 10.49, 10.5, 11., 11.5, 20.1):
            self.assertFalse(play.played(reader, BLACK, at))
        self.assertEqual(play.attempts, 6)
        self.assertEqual([i for i, c in enumerate(reader.played.call_args_list) if c.kwargs], [0, 2, 3])
        self.assertEqual(play.tick_stats["hand_after"], [])

    def test_marker_after_throttles_failed_reads_and_preserves_rises(self):
        from drapo.stream import _PendingPlay

        play = _PendingPlay(BOARD, 2, None, 10.)
        play.tick_stats["marker_after"] = []
        skills = Mock()
        skills.marker_ticks.side_effect = [None, ValueError(), True, 8, 5, 6] + [0]*14
        for step in range(82):
            at = 10. + step / 8
            play.observe_marker(at, skills, BLACK, BOARD)
            play.observe(at)
        self.assertEqual(skills.marker_ticks.call_count, 20)
        self.assertEqual(play.tick_stats["marker_after"], [[2125, 5], [2625, 6]] +
                         [[ms, 0] for ms in range(3125, 10000, 500)])

    async def test_countdown_on_same_board_uses_commit_or_first_valid_sample(self):
        final = Board(BOARD.field, BOARD.hand, BOARD.y + 8, .97)
        for commit, end, drop in ((6, "seen", 100), (None, "timeout", 300)):
            rows, _ = await self.play_sequence(BOARD, BOARD, final, BOARD, OTHER, BOARD, BOARD, BOARD, BOARD, end,
                                               ticks=(7, 7, commit, 5, 1, 4, True, 8, 3))
            row, = rows
            self.assertEqual(row["marker_y"], 629)
            self.assertEqual(row["cue_ticks"], 7)
            self.assertEqual(row.get("commit_ticks"), commit)
            self.assertEqual("commit_ticks" in row, commit is not None)
            self.assertEqual(row["outcome"], "seen_on_field" if end == "seen" else "unverified")
            self.assertEqual((row["tick_samples"], row["tick_min"], row["tick_drop_ms"]), (3, 3, drop))

    def test_input_marker_only_reports_valid_pixel_heights(self):
        from drapo.stream import _PendingPlay

        for y, expected in ((0, 0), (1421, 1199), (1422, None), (-1, None), (True, None), (745., None), (None, None)):
            info = {}
            board = SimpleNamespace(y=y) if y is not None else SimpleNamespace()
            _PendingPlay(board, 2, None, 10.).measure_input(info, 9., 9.5, None, None)
            self.assertEqual("marker_y" in info, expected is not None)
            self.assertEqual(info.get("marker_y"), expected)

    def test_countdown_ignores_duplicate_and_expired_observations(self):
        from drapo.stream import _PendingPlay

        play = _PendingPlay(BOARD, 2, None, 10.)
        play.observe(10., 3)
        self.assertEqual(play.tick_stats, {})
        play.measure_input({}, 9., 9.5, 7, 6)
        for at, value in ((10., 5), (10.1, 6), (10.1, 5), (10.05, 4), (20., 0), (20.1, 0)):
            play.observe(at, value)
        self.assertEqual(play.tick_stats, dict(tick_samples=2, tick_min=0, tick_drop_ms=10000))

    async def test_same_hand_does_not_rearm_on_blanks_field_enabled_timeout_or_reconnect(self):
        guided = Board(BOARD.field, BOARD.hand, BOARD.y, .97, (1, 3, 4))
        for first, gap, repeated in ((BOARD, (), OTHER), (BOARD, (), guided), (guided, (), BOARD),
                                     (BOARD, ("timeout",), BOARD), (BOARD, (VideoLost,), BOARD)):
            with self.subTest(first=first, gap=gap, repeated=repeated):
                rows, blocked = await self.play_sequence(first, first, first, *gap, None, None,
                                                         repeated, repeated, repeated, None, None, BOARD, BOARD, BOARD)
                self.assertEqual(blocked, 1)
                row, = rows
                self.assertEqual(row["outcome"], "unverified" if gap == ("timeout",) else "unknown")
                if gap == ("timeout",):
                    self.assertEqual(row["confirmation_reason"], "no_confirmation")

    async def test_first_block_and_last_same_board_are_observations_only(self):
        from drapo.tactics import Situation

        def setup(args, phone, reopen, skills):
            phone.sequence = FIRST.seq + 1
            skills.stable.return_value = skills.read.return_value = Situation()

        for repeated, ticks in ((BOARD, 5), (OTHER, None)):
            with self.subTest(repeated=repeated):
                rows, blocked = await self.play_sequence(
                    BOARD, BOARD, BOARD, None, None, repeated, repeated, None, None, BOARD, BOARD, "timeout",
                    ticks=(None,) * 6 + (ticks, None, None, None, 3, None), setup=setup)
                row, = rows
                self.assertEqual((blocked, row["outcome"]), (1, "unverified"))
                self.assertEqual((row["blocked_ms"], row["last_same_ms"]), (400, 800))
                self.assertIs(row["blocked_same_board"], repeated is BOARD)
                self.assertEqual(row.get("blocked_ticks"), ticks)
                self.assertEqual("blocked_ticks" in row, ticks is not None)

        for tail in (("foreign_hand", BOARD, "seen"), (VideoLost, BOARD, "seen"),
                     ("stale_hand", "seen"), ("timeout", None, None, BOARD, BOARD)):
            with self.subTest(tail=tail):
                rows, _ = await self.play_sequence(BOARD, BOARD, BOARD, *tail, setup=setup)
                row, = rows
                self.assertNotIn("last_same_ms", row)
                self.assertNotIn("blocked_ms", row)

    def test_partial_hands_need_a_known_rank_change_in_the_same_position(self):
        from drapo.stream import _hand_changed

        for unknown in (0, None, "?", True, 14):
            partial = (3, unknown, 10, 13)
            self.assertFalse(_hand_changed(BOARD.hand, partial))
            self.assertFalse(_hand_changed(partial, BOARD.hand))
            self.assertFalse(_hand_changed(partial, (0, 7, 10, 13)))
            self.assertTrue(_hand_changed(partial, (1, 7, 10, 13)))

    async def test_field_confirmation_releases_the_hand_for_the_next_deal(self):
        rows, blocked = await self.play_sequence(BOARD, BOARD, BOARD, "seen", None, BOARD, BOARD, BOARD, "seen")
        self.assertEqual(blocked, 0)
        self.assertEqual([row["outcome"] for row in rows], ["seen_on_field", "seen_on_field"])

    async def test_verified_new_hand_at_same_slot_preserves_old_unverified_play(self):
        new = Board(BOARD.field, (1, 7, 10, 13), BOARD.y, .97)
        for replay in ((), (OTHER, OTHER)):
            with self.subTest(replay=replay):
                rows, blocked = await self.play_sequence(BOARD, BOARD, BOARD, None, None, *replay, new, new, new, "seen")
                self.assertEqual(blocked, int(bool(replay)))
                old, current = rows
                self.assertEqual((old["slot"], current["slot"]), (2, 2))
                self.assertEqual((old["outcome"], old["confirmation_reason"]), ("unverified", "hand_changed"))
                self.assertGreater(old["changed_board_frames"], 0)
                self.assertEqual(old["confirmation_attempts"], 2)
                self.assertEqual(current["outcome"], "seen_on_field")

    async def test_transient_new_hand_cannot_replace_a_later_field_confirmation(self):
        transient = Board(BOARD.field, (1, 7, 10, 13), BOARD.y, .97)
        rows, _ = await self.play_sequence(BOARD, BOARD, BOARD, None, None, transient, transient, BOARD, "seen")
        self.assertEqual([row["outcome"] for row in rows], ["seen_on_field"])

    async def test_unverified_trace_includes_first_and_last_observation_gaps(self):
        from portal.plays import PlayTrace, safe_plays

        for middle, gap in ((18.5, 7500), (12., 9100)):
            source = FakeSource()
            source.now = 10.
            times = iter((10.1, 10.2, 10.3, 10.5, middle, 21.1))
            stop, events = Event(), []
            async def get(last, timeout):
                at = next(times)
                source.now = max(source.now, at)
                source.number += 1
                return source.number, object(), at
            source.get = get
            def acknowledge(*args, **kwargs):
                source.now = 11.
                return {"seq": 82}
            def report(**data):
                events.append(data)
                if data.get("play") == "unverified":
                    stop.set()
            phone = Mock(path="/devices/mock")
            phone.call.return_value = {"data": {"foreground": True}}
            phone.act.side_effect = acknowledge
            reader = Mock(detail={"marker": .92, "confirmation_stage": 2})
            reader.read.side_effect = [BOARD]*3 + [None]*3
            reader.played.return_value = False
            args = SimpleNamespace(route=Path("tests/no_route"), seconds=30, limit=2, idle=30,
                                   team="mixed", execute=True, report=report)
            with (patch("drapo.stream.time", SimpleNamespace(monotonic=lambda: source.now)),
                  patch("drapo.stream.as_frame", return_value=FIRST), patch("drapo.vision.Reader", return_value=reader)):
                await process(phone, source, FIRST, args, stop)
            sent, = [e for e in events if "pick" in e]
            missed, = [e for e in events if e.get("play") == "unverified"]
            self.assertEqual((sent["input_start_ms"], sent["input_ack_ms"]), (100, 800))
            self.assertFalse({"cue_ticks", "commit_ticks"} & sent.keys())
            self.assertEqual(missed["tick_samples"], 0)
            self.assertFalse({"tick_min", "tick_drop_ms"} & missed.keys())
            self.assertEqual(missed["confirmation_stage"], "other_hand_unverified")
            trace, detail = PlayTrace(0, 0), {}
            trace.record(detail, sent)
            trace.record(detail, missed)
            retained, = safe_plays(detail["plays"])
            self.assertEqual(retained["confirmation_stage"], "other_hand_unverified")
            for row in (missed, retained):
                self.assertEqual((row["same_board_frames"], row["changed_board_frames"]), (0, 0))
                self.assertEqual(row["confirmation_stages"], [0, 1, 0, 0])
                self.assertIs(row["deadline_no_board"], True)
                self.assertIs(row["confirmation_reconnected"], False)
            for change in (dict(confirmation_stage="unknown"), dict(confirmation_attempts=0)):
                self.assertNotIn("confirmation_stage", safe_plays([dict(retained, **change)])[0])
            self.assertEqual((missed["hand"], missed["slot"]), (sent["hand"], sent["pick"]["slot"]))
            self.assertEqual((missed["reason"], missed["after_ack_ms"], missed["confirmation_attempts"],
                              missed["max_observation_gap_ms"]), ("no_confirmation", 10100, 1, gap))
            reader.played.assert_called_once()
            phone.act.assert_called_once()

    async def test_unverified_visible_boards_do_not_trigger_extra_confirmation_after_reconnect(self):
        for reason, end in (("timer_elapsed", 11.2), ("no_confirmation", 20.5)):
            source = FakeSource()
            source.now = 10.
            times = iter((10.1, 10.2, 10.3, None, 10.6, 10.8, 11., end))
            stop, events = Event(), []

            async def get(last, timeout):
                at = next(times)
                if at is None:
                    raise VideoLost("video dropped")
                source.now = at
                source.number += 1
                return source.number, object(), at

            def report(**data):
                if data.get("play") == "unverified":
                    events.append(data)
                    stop.set()

            source.get = get
            phone = Mock(path="/devices/mock")
            phone.call.return_value = {"data": {"foreground": True}}
            phone.act.return_value = {"seq": 82}
            reader = Mock(detail={"marker": .92})
            reader.read.side_effect = [BOARD] * 4 + [OTHER, Board(BOARD.field, BOARD.hand, BOARD.y + 9, .97), BOARD]
            skills = Mock()
            skills.ticks.side_effect = lambda *_: 0 if source.now == end and reason == "timer_elapsed" else 7
            args = SimpleNamespace(route=Path("tests/no_route"), seconds=30, limit=2, idle=30,
                                   team="mixed", execute=True, report=report, grassland=True)
            with (patch("drapo.stream.time", SimpleNamespace(monotonic=lambda: source.now)),
                  patch("drapo.stream.as_frame", return_value=FIRST), patch("drapo.vision.Reader", return_value=reader),
                  patch("drapo.skills.SkillReader", return_value=skills)):
                await process(phone, source, FIRST, args, stop, reopen=AsyncMock(return_value=source))
            missed, = events
            self.assertEqual(missed["reason"], reason)
            self.assertEqual((missed["same_board_frames"], missed["changed_board_frames"]), (2, 2))
            self.assertEqual(missed["confirmation_attempts"], 0)
            self.assertEqual(missed["confirmation_stages"], [0, 0, 0, 0])
            self.assertIs(missed["deadline_no_board"], False)
            self.assertIs(missed["confirmation_reconnected"], True)
            self.assertEqual(missed["tick_samples"], 0)
            self.assertFalse({"tick_min", "tick_drop_ms"} & missed.keys())
            reader.played.assert_not_called()
            phone.act.assert_called_once()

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
