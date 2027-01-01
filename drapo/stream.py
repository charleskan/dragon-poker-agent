import asyncio
from contextlib import asynccontextmanager, AsyncExitStack, suppress
from dataclasses import replace
import time
import secrets
from uuid import UUID

import cv2 as cv

from .device import Frame, PACKAGE
from .window import FrameWindow
from .agent_input import Proposal, live_guarded


def presentation(video):
    if getattr(video,"pts",None) is not None and getattr(video,"time_base",None) is not None:
        return float(video.pts*video.time_base)
    return None


class VideoLost(RuntimeError):
    pass


class _LiveHandExpired(Exception):
    pass


def _valid_ticks(value):
    return type(value) is int and 0 <= value <= 7


class _PendingPlay:
    def __init__(self, board, slot, hand, at, connection=0):
        from .vision import CONFIRMATION_STAGES

        self.board = board
        self.connection = connection
        self.slot = slot
        self.hand = hand
        self.sent_at = self.last = at
        self.attempts = 0
        self.stage = 0
        self.stages = [0] * len(CONFIRMATION_STAGES)
        self.same_board_frames = self.changed_board_frames = 0
        self.max_gap = 0.
        self.tick_stats = {}
        self.next_marker = at
        self.next_hand = at
        self.hand_reads = 0

    def measure_input(self, info, at, start, cue, commit):
        info["input_start_ms"] = max(0, round(1000 * (start - at)))
        info["input_ack_ms"] = max(info["input_start_ms"], round(1000 * (self.sent_at - at)))
        y = getattr(self.board, "y", None)
        if type(y) is int and 0 <= (marker_y := round(y * 540 / 640)) < 1200:
            info["marker_y"] = marker_y
        if _valid_ticks(cue):
            info["cue_ticks"] = cue
        if _valid_ticks(commit):
            info["commit_ticks"] = commit
        self.tick_base = info.get("commit_ticks")
        self.tick_stats["tick_samples"] = 0

    def observe(self, at, value=None):
        stats = self.tick_stats
        if stats and self.last < at <= self.sent_at + 10 and _valid_ticks(value):
            stats["tick_samples"] += 1
            stats["tick_min"] = min(stats.get("tick_min", value), value)
            if self.tick_base is None:
                self.tick_base = value
            elif value < self.tick_base and "tick_drop_ms" not in stats:
                stats["tick_drop_ms"] = round(1000 * (at - self.sent_at))
        if at >= self.last:
            self.max_gap = max(self.max_gap, at - self.last)
            self.last = at

    def observe_marker(self, at, skills, image, board):
        rows = self.tick_stats.get("marker_after")
        if (rows is None or self.changed_board_frames or len(rows) >= 20 or at < self.next_marker
                or not self.last < at <= self.sent_at + 10):
            return
        ms = round(1000 * (at - self.sent_at))
        if rows and ms - rows[-1][0] < 500:
            return
        self.next_marker = at + .5
        with suppress(Exception):
            value = skills.marker_ticks(image, board)
            if _valid_ticks(value):
                rows.append([ms, value])

    def played(self, reader, image, at=None):
        self.attempts += 1
        rows = self.tick_stats.get("hand_after")
        if (rows is not None and at is not None and self.hand_reads < 3 and not self.changed_board_frames
                and self.next_hand <= at <= self.sent_at + 10
                and (not rows or round(1000 * (at - self.sent_at)) >= rows[-1][0] + 500)):
            self.next_hand = at + .5
            self.hand_reads += 1
            sample = {}
            confirmed = reader.played(image, self.board, self.slot, observation=sample)
            if sample.keys() == {"slot", "others", "field"}:
                rows.append([round(1000 * (at - self.sent_at)), sample["slot"], sample["others"], sample["field"]])
        else:
            confirmed = reader.played(image, self.board, self.slot)
        if not confirmed and (stage := reader.detail.pop("confirmation_stage", 0)):
            self.stage = max(self.stage, stage)
            self.stages[stage-1] += 1
        return confirmed


class SessionGuard:
    def __init__(self, stop, seconds):
        self.stop=stop
        self.seconds=seconds
        self.begin=time.monotonic()
        self.wall=time.time()
        self.expired=False

    def is_set(self):
        elapsed=time.monotonic()-self.begin
        wall=time.time()-self.wall
        if max(elapsed,wall)>=self.seconds or abs(elapsed-wall)>4:
            self.expired=True
        return self.expired or self.stop.is_set()


class Latest:
    def __init__(self):
        self.event = asyncio.Event()
        self.number = 0
        self.last = None
        self.error = None
        self.origin = None
        self.dropped = 0

    def put(self, frame, now):
        if frame.pts is not None and frame.time_base is not None:
            offset = now - float(frame.pts * frame.time_base)
            self.origin = min(self.origin, offset) if self.origin is not None else offset
            if offset - self.origin > .45:
                self.dropped += 1
                return
        self.last = (frame, now)
        self.number += 1
        self.event.set()

    def close(self, error='Live video ended'):
        self.error = error
        self.event.set()

    async def get(self, previous, timeout=5.):
        async def wait():
            while self.number <= previous and not self.error:
                self.event.clear()
                await self.event.wait()
        await asyncio.wait_for(wait(), timeout=timeout)
        if self.error:
            raise VideoLost(self.error)
        frame, at = self.last
        if time.monotonic() - at > .45:
            raise VideoLost('Video stalled')
        return self.number, frame, at


def ice_config(info):
    from aiortc import RTCConfiguration,RTCIceServer
    servers = []
    for item in info.get('ice_servers',[]):
        urls=item.get('urls') or []
        if isinstance(urls,str):
            urls=[urls]
        urls=[u for u in urls if u.startswith(('turn:','turns:','stun:'))]
        if urls:
            servers.append(RTCIceServer(urls=urls, username=item.get('username'),
                                        credential=item.get('credential')))
    return RTCConfiguration(iceServers=servers)


def video_peer(config):
    from aiortc import RTCPeerConnection,RTCRtpReceiver
    pc=RTCPeerConnection(config)
    transceiver=pc.addTransceiver('video',direction='recvonly')
    codecs = RTCRtpReceiver.getCapabilities('video').codecs
    transceiver.setCodecPreferences(sorted(codecs,key=lambda c:c.mimeType!='video/H264'))
    return pc


@asynccontextmanager
async def connect(phone, *, data_channel=False):
    if hasattr(type(phone),"video"):
        async with phone.video() as source:
            yield source,None
        return
    from aiortc import RTCSessionDescription
    def signal(method, endpoint, payload=None):
        return phone.call(method, phone.path + endpoint, payload)
    viewer = 'pve-' + secrets.token_hex(5)
    info=await asyncio.to_thread(signal,'GET','/ice?viewer='+viewer)
    pc=video_peer(ice_config(info))
    latest=Latest()
    tasks=[]
    channel=pc.createDataChannel('input') if data_channel else None

    async def drain(track):
        try:
            while True:
                video=await track.recv()
                latest.put(video,time.monotonic())
        except Exception as err:
            latest.close('Video receiver ended: '+type(err).__name__)

    @pc.on('track')
    def track(track):
        if track.kind=='video':
            tasks.append(asyncio.create_task(drain(track)))

    @pc.on('connectionstatechange')
    def state():
        if pc.connectionState in ('failed','closed'):
            latest.close('WebRTC '+pc.connectionState)

    try:
        await asyncio.wait_for(pc.setLocalDescription(await pc.createOffer()),12.)
        offer=pc.localDescription
        response=await asyncio.to_thread(signal,'POST','/stream',
            dict(type=offer.type,sdp=offer.sdp,viewer=viewer))
        answer=response.get('answer',response)
        sdp=answer.get('sdp') if isinstance(answer,dict) else answer
        if not isinstance(sdp,str) or not sdp.startswith('v=0'):
            raise RuntimeError('No SDP answer on Clousd stream')
        await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp,type='answer'))
        yield latest,channel
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks,return_exceptions=True)
        await pc.close()


def as_frame(video, width, height, seq):
    if (min(video.width,video.height,width,height)<240 or video.height<=video.width or
            abs(video.height/video.width-height/width)>.03):
        raise RuntimeError('Video geometry changed')
    target=min(540,video.width)
    array=video.reformat(width=target,height=round(target*video.height/video.width),
                         format='bgr24').to_ndarray()
    return Frame(array,PACKAGE,width,height,seq)


def require_foreground(phone, screen_log=None):
    try:
        if hasattr(type(phone),'check_game'):
            return phone.check_game()
        d=phone.call('POST',phone.path+'/action',dict(op='app_info',package=PACKAGE))
        if d.get('data',{}).get('foreground') is not True:
            raise RuntimeError('Dragon Poker left the foreground')
    except Exception:
        if screen_log is not None:
            screen_log.remember(None)
        raise


def _game_frame(video, initial, seq, screen_log):
    try:
        frame = as_frame(video, initial.width, initial.height, seq)
        if frame.package != PACKAGE:
            raise RuntimeError('Dragon Poker left the foreground')
        return frame
    except Exception:
        if screen_log is not None:
            screen_log.remember(None)
        raise


def verified_menu(phone,identity,image,stop):
    if stop.is_set() or identity is None or not identity.owns(image):
        return False
    require_foreground(phone)
    return not stop.is_set()


def confirm_same(board, page, other, new_page):
    if board:
        return bool(other and board.field==other.field and board.hand==other.hand and board.enabled==other.enabled and
                    abs(board.y-other.y)<=8)
    return bool(page and page==new_page)


def _hand_changed(previous, current):
    return len(previous) == len(current) == 4 and any(
        type(a) is type(b) is int and 1 <= a <= 13 and 1 <= b <= 13 and a != b
        for a, b in zip(previous, current))


class _CaptionStats:
    def __init__(self, row, hand, connection=0):
        self.row = row
        self.hand = tuple(hand)
        self.reference = self.hand
        self.connection = connection
        self.previous = None

    def close(self, board=None, pending=False):
        if self.hand is None:
            return
        if pending:
            reason = "pending"
        elif board is None:
            reason = "assist"
        else:
            hand = getattr(board, "hand", None)
            current = tuple(hand) if isinstance(hand, (tuple, list)) else ()
            if _hand_changed(self.hand, current):
                reason = "board_changed"
            elif (len(current) == 4 and all(type(n) is int and 1 <= n <= 13 for n in self.hand + current)
                  and self.hand == current):
                reason = "board_same"
            else:
                reason = "board_unknown"
        self.row["caption_close_" + reason] = 1
        self.hand = None

    def checked(self, ready):
        if self.hand is None and type(ready) is bool:
            self.row["caption_board_checked"] = 1
            if ready:
                self.row["caption_board_ready"] = 1

    def observe_gate(self, board, window, connection, rejection, accepted, ready):
        previous, self.previous = self.previous, None
        count = self.row.get("caption_hand_changed", 0)
        if (connection != self.connection or count >= 1024 or not window.items
                or not _hand_changed(self.reference, board.hand)
                or not all(type(n) is int and 1 <= n <= 13 for n in (*self.reference, *board.hand))):
            return
        current = window.items[-1]
        self.row["caption_hand_changed"] = count + 1
        self.previous = current.number
        if (len(window.items) < 2 or window.items[-2].number != previous
                or window.items[-2].sequence != current.sequence or window.items[-2].at >= current.at):
            return
        if accepted:
            result = "ready" if ready else "blocked"
        elif rejection in ("locked", "late"):
            result = rejection
        else:
            return
        key = "caption_hand_" + result
        self.row[key] = self.row.get(key, 0) + 1


class _LateCaption:
    def __init__(self, seq, connection):
        self.seq, self.connection = seq, connection
        self.reset()

    def reset(self):
        self.state = self.previous = None

    def sample(self, item, image, hud, bands=None, shared=None):
        from .stream_menu import ScreenObserver
        from portal.vmos_panels import caption_candidate

        if item.sequence != self.seq or item.cue != "unknown":
            self.reset()
            return
        shapes, strong = shared if type(shared) is tuple else (None, None)
        if not self.state:
            self.state = int(strong if strong is not None else ScreenObserver.strong_hud(hud, image))
            return
        if self.state == 4:
            return
        prior, self.previous = self.previous, None
        if shapes is None:
            shapes = frozenset(band.shape for _, band in caption_candidate(image, bands=bands))
        if not shapes:
            return
        if strong is None:
            strong = ScreenObserver.strong_hud(hud, image)
        self.state = max(2, self.state)
        if (prior and prior[0] == item.epoch and prior[1] < item.number
                and 0 < item.at - prior[2] <= 1 and prior[3] & shapes):
            self.state = max(self.state, 3 + int(strong and prior[4]))
        self.previous = item.epoch, item.number, item.at, shapes, strong

    def take(self, connection):
        state = self.state
        self.reset()
        if state is not None:
            return 1 + int(connection != self.connection), state


def _reward_ack(session, step, frame, seq, current, connection):
    from portal.jev_menu import menu_image
    from portal.menu_session import MENU_MAX_AGE, RESULTS_GOAL
    from portal.menus import normalize

    prior = getattr(step, "reward_review", None)
    if (prior is None or session.before is not prior or session.pending.source != RESULTS_GOAL
            or session.pending.action != "tap" or session.neutral_return is not True or not session.single_battle
            or step.connection != connection or type(current) is not int or type(seq) is not int
            or not 0 < seq < 2**53 or not current == seq == step.seq + 1 == frame.seq + 1
            or not prior.seq < frame.number or not 0 < frame.captured - prior.at <= MENU_MAX_AGE):
        return
    return seq, connection, session.pending, prior.image.copy(), menu_image(normalize(frame.image))


class _FirstBoard:
    def __init__(self, row, board, epoch, at, start, end):
        self.row, self.board, self.epoch, self.at = row, board, epoch, at
        row.update(first_board_samples=1, first_observed_ms=max(0, round(1000*(end-start))),
                   first_board_elapsed_ms=max(0, round(1000*(end-at))))

    def advance(self, board, epoch, at):
        self.row.setdefault("first_next_ms", max(0, round(1000*(at-self.at))))
        if self.epoch == epoch and confirm_same(self.board, None, board, None):
            return self

    def checked(self, ready):
        if "first_next_ms" in self.row:
            self.row["first_ready"] = int(ready or self.row.get("first_ready", 0))
            self.row.setdefault("first_sent", 0)

    def acknowledged(self, board):
        if self.row.get("first_ready") and confirm_same(self.board, None, board, None):
            self.row["first_sent"] = 1


def within_turn(age,cue_age,remaining):
    if age>3.6 or cue_age>4.1:
        return False
    if age>2.25 or cue_age>2.6:
        return remaining is not None and remaining>=4
    if age>1.25:
        return remaining is not None and remaining>=3
    return remaining is None or remaining>=2


async def guarded_input(phone, action, frame, *, before_input=None):
    checks = {"before_input": before_input} if before_input else {}
    result=await asyncio.to_thread(phone.act,action,frame=frame,**checks)
    seq=result.get('seq') if isinstance(result,dict) else None
    if type(seq) is not int or seq<=frame.seq or (before_input and seq != frame.seq + 1):
        raise RuntimeError('No new action sequence. Stopping without retry.')
    return seq


def redraw_matches(before,after):
    return (before.enabled==after.enabled==(1,2,3,4) and before.field==after.field
            and abs(before.y-after.y)<=8 and len(set(after.hand))==4
            and len(set(before.hand)&set(after.hand))==1)


async def refresh_hand(phone,latest,number,initial,seq,prior,reader,end,stop,
                       *,redraw=False,accept=None):
    if stop.is_set() or time.monotonic()>=end:
        return number,None
    fence=time.monotonic()
    screen_log = getattr(phone, 'screen_log', None)
    await asyncio.to_thread(require_foreground,phone,screen_log)
    after=time.monotonic()
    first=None
    samples=FrameWindow()
    until=min(end,after+(1.65 if redraw else 1.))
    while not stop.is_set() and time.monotonic()<until:
        try:
            number,video,at=await latest.get(number,timeout=min(.35,max(.01,until-time.monotonic())))
        except (asyncio.TimeoutError,VideoLost):
            break
        if at<max(fence,after-.12):continue
        frame = _game_frame(video, initial, seq, screen_log)
        if screen_log is not None:
            screen_log.remember(frame.image, 'battle')
        board=reader.read(frame.image)
        if not samples.push(frame.image,at=at,received=time.monotonic(),number=number,
                            sequence=seq,cue='hand' if board else 'unknown',
                            key=(board.hand,board.field,board.enabled) if board else (),
                            pts=presentation(video)):
            first=None
            continue
        if not board:
            first=None
            continue
        if redraw:
            if prior.field!=board.field or prior.enabled!=board.enabled:
                break
            if not redraw_matches(prior,board):
                first=None
                continue
        elif not confirm_same(prior,None,board,None):
            break
        if accept and not accept(frame,board):
            first=None
            continue
        if first and not confirm_same(first[2],None,board,None):
            break
        if first and at-first[1]>=.065:
            if at-first[1]>.38:
                first=None
            elif (samples.stable(time.monotonic()) and time.monotonic()-at<.28
                    and time.monotonic()<end and not stop.is_set()):
                return number,(first[0],frame,board,at)
        if first is None:first=frame,at,board
    return number,None


def _failure_phase(runs, reason, cue, victory):
    if reason in ('home_unverified', 'login_unavailable', 'session_conflict'):
        return 'login'
    if reason == 'clear_unverified' or cue == 'results' or victory or runs.returning:
        return 'results'
    if runs.in_battle:
        return 'battle'
    if cue in ('stage', 'difficulty') or reason in ('stp_unverified', 'stp_unavailable', 'cost_changed'):
        return 'stage'
    return 'confirm' if cue == 'depart' or getattr(runs, 'permit', False) else 'menu'


async def process(phone, latest, initial, args, stop, *, reopen=None):
    from .vision import CONFIRMATION_STAGES, Reader, hand_motion
    from .skills import SkillReader
    from .runtime import event as default_event, analyze, Gate, Runs
    from .route import Route
    reader,gate=Reader(),Gate()
    router=getattr(args,'router',None)
    window=FrameWindow()
    learning=getattr(args,'visual_route',None)
    navigating = getattr(learning, "agent_navigation", False) is True and args.execute
    if router:
        from .semantic import Journey
        router.window=window
        if not navigating:
            Runs=Journey
    skills=None
    if getattr(args,'grassland',False) and getattr(args,'skills',True):
        skills=SkillReader()
        if getattr(args,'equipped',None):
            skills.set_equipped(args.equipped)
    route=getattr(args,'calibrated',None) or Route(args.route)
    menu_step = discarded_request = None
    discarded_result = None
    discarded_hand = False
    if navigating:
        from .stream_menu import ScreenObserver, MenuStep
        from .trial import REFILL_DISMISSALS
        from .window import menu_pixels
        from portal.vmos_hud import battle_hud
        from portal.vmos_observer import same_menu
        from portal.menu_session import MENU_MAX_AGE, RESULTS_GOAL, MenuSession, NavigationIncomplete
        from portal.settlement import confirm_neutral_next, confirm_return_menu, next_page_point
        observer = ScreenObserver()
        battle_indicators = (skills or SkillReader()).battle_indicators
    outcome_task=None
    if learning and (not router or learning is not route):
        raise RuntimeError('Visual route requires a session window')
    identity = getattr(args, 'identity', None)
    screen_log = (getattr(args, 'screen_log', None)
                  if learning and args.execute and identity is not None else None)
    battle_tick = getattr(screen_log, 'battle_tick', None)
    trace_selection = getattr(screen_log, 'trace_selection', False) is True
    clear_probe = (getattr(screen_log, 'observe_clear', None) if navigating
                   and (trace_selection or getattr(screen_log, 'review_outcome', False) is True) else None)

    def observe_clear(at, image=None, *, played=False):
        try:
            return clear_probe(at, image, played=played, epoch=window.epoch, frame_number=number,
                               seq=seq, connection=restarts, hud=battle_indicators if not menu_step else None)
        except Exception:
            pass

    first_miss = outcome_sample = previous_menu = None
    consulted = False
    event=getattr(args,'report',default_event)
    runs=Runs(getattr(args,'runs',1),steps=getattr(route,'steps',()),require_home=bool(
        not navigating and getattr(args,'grassland',False) and getattr(args,'launch',False)))
    finish=getattr(args,'finish_round',None)
    entry_session = None
    departure = entered_departure = None
    refill_from = getattr(getattr(args, "screen_log", None), "__dict__", {}).get("refill_done_from")
    refill_view = None
    first_next = None
    return_ack = None
    sealed_seq = None
    neutral_proof = None
    first_board = None
    caption_stats = None
    late_probe = late_return = None
    reward_return = None
    next_deal = None
    battle_seq = verified_seq = verified_hand = None
    resumed_gap = False
    victory=False
    unreadable=0
    def finished():
        return bool(finish and finish.is_set() and entry_session is None and not runs.in_battle and not runs.returning)
    seq=initial.seq
    if initial.package!=PACKAGE or type(seq) is not int or seq<0:
        if screen_log is not None:
            screen_log.remember(None)
        raise RuntimeError('Game observation required before streaming')
    if screen_log is not None:
        screen_log.remember(initial.image, 'menu')
    if refill_from is not None:
        if not navigating or screen_log is None:
            raise RuntimeError("Missing VMOS navigation session")
        try:
            valid = type(refill_from) is str and str(UUID(refill_from)) == refill_from
        except ValueError:
            valid = False
        if (not valid or not trace_selection or runs.limit != 1
                or getattr(args, "pool_guard", False) is not True or getattr(args, "live_source", None) is not None
                or getattr(screen_log, "seek_shortage", False) is True or router.agent is not None
                or phone.screen_log is not screen_log or learning.screen_log is not screen_log
                or identity is not learning.identity or type(phone.sequence) is not int
                or phone.sequence != seq):
            raise NavigationIncomplete("未能核實回體完成提示的單局來源。")
    number=observed=count=skipped=0
    began=time.monotonic()
    deadline=min(began+args.seconds, getattr(args, "vmos_until", float("inf")))
    last_progress=time.monotonic()
    checked=last_progress
    last_frame=0.
    failure = cue = None

    def fail(reason):
        nonlocal failure
        failure = reason
        event(device=phone.name, stopped=reason)

    def verify_menu_input():
        if stop.is_set() or finished() or time.monotonic() >= deadline or seq != menu_step.seq:
            raise NavigationIncomplete("任務已停止或手機操作序號已變更。")

    def verify_live_menu_input():
        video, captured = latest.last
        if time.monotonic() - frame.captured > window.max_age:
            current = _game_frame(video, initial, seq, screen_log)
            if not same_menu(menu_pixels(frame.image), menu_pixels(current.image)):
                raise NavigationIncomplete("選單已變更，沒有操作。")
        now = time.monotonic()
        if latest.error or not frame.captured <= captured <= now or now - captured > window.max_age:
            raise NavigationIncomplete("選單畫面已過期，沒有操作。")
        if not session.frames or not 0 <= now - session.frames[-1].at <= MENU_MAX_AGE:
            raise NavigationIncomplete("選單提案已過期，沒有操作。")
        verify_menu_input()

    def verify_shortage_input():
        def menu_body(image):
            return cv.resize(image, (108, 240), interpolation=cv.INTER_AREA)[20:]

        verify_menu_input()
        try:
            video, captured = latest.last
            current = _game_frame(video, initial, seq, screen_log)
            screen_log.remember(current.image, "menu")
            matches = identity.owns(current.image) and same_menu(menu_body(frame.image), menu_body(current.image))
            now = time.monotonic()
            if (matches and not latest.error and frame.captured <= captured <= now
                    and now - captured <= window.max_age and now - session.frames[-1].at <= MENU_MAX_AGE):
                verify_menu_input()
                return
        except Exception:
            pass
        raise NavigationIncomplete("出發畫面已變更或無法核對，沒有操作。")

    def verify_refill_input():
        verify_menu_input()
        video, captured = latest.last
        current = _game_frame(video, initial, seq, screen_log)
        if (latest.error or not frame.captured <= captured <= time.monotonic()
                or learning.refill_tap_rejection(current.image, refill_view, decision) is not None
                or time.monotonic() - captured > window.max_age or phone.sequence != seq
                or screen_log.refill_done_from != refill_from or menu_step.connection != restarts):
            raise NavigationIncomplete("回體提示已改變，沒有操作。")
        verify_menu_input()

    def neutral_ack_matches(session, first_seq):
        expected = {RESULTS_GOAL: first_seq, "loss_return": first_seq + 1}
        return session.pending and session.pending.action == "tap" and seq == expected.get(session.pending.source)

    def start_probes(first, prior, n, connection):
        if (getattr(args, "pool_guard", False) is not True or hasattr(args, "live_source") or live_guarded(phone)
                or phone.screen_log is not screen_log or screen_log.round != "1" or runs.started != 1 or runs.limit != 1
                or not runs.in_battle or type(phone.sequence) is not int or phone.sequence != seq
                or connection != restarts or not (n < number and at < last_frame) or board.enabled != (1, 2, 3, 4)):
            return
        with suppress(Exception):
            if (evidence.seq == frame.seq == seq - 1 and penultimate_at == evidence_at < last_frame
                    and confirm_same(prior_board, None, board, None) and len(board.hand) == 4
                    and all(type(v) is int and 1 <= v <= 13 for v in board.hand)):
                motion = hand_motion(evidence.image, prior_board, frame.image, board, pending.slot)
                if motion is not None:
                    info["hand_motion"] = motion
        if (not first.seq == frame.seq == seq - 1 or first is frame or first.image is frame.image
                or not confirm_same(prior, None, board, None)):
            return
        pending.hand_epoch = None
        pending.tick_stats["hand_after"] = []
        if not skills:
            return
        samples = []
        for image, layout in ((first.image, prior), (frame.image, board)):
            result = skills.marker_probe(image, layout)
            if result is None:
                return
            bars, cpu, slots = result
            if (bars is not None and not _valid_ticks(bars) or type(cpu) is not bool
                    or type(slots) is not tuple or len(slots) != 4
                    or any(type(s) is not str or s not in ("unknown", "attack", "fusion") for s in slots)):
                return
            samples.append(dict(ticks=bars, cpu_only=cpu, skills=list(slots)))
        info["marker_probe"] = samples
        pending.tick_stats["marker_after"] = []

    def controlled_hand(session, step=None):
        return not (not trace_selection or hasattr(args, "live_source")
                or getattr(args, "pool_guard", False) is not True or phone.screen_log is not screen_log
                or screen_log.round != "1" or runs.started != 1 or runs.limit != 1 or runs.finished
                or not runs.in_battle or runs.returning or entry_session is not None or not learning.battle_seen
                or victory or learning.loss_return or session.win_confirmed or session.neutral_return
                or pending or watching or locked_hand is not None or menu_step is not step or session.pending
                or discarded_result or discarded_request and not discarded_request.done()
                or assist and (assist.task or assist.response or assist.watching) or router.counts.get("agentInputs")
                or not count == confirmed > 0 or battle_seq is None or battle_seq + confirmed != seq
                or type(current := phone.sequence) is not int or current != seq)

    def verify_split_input():
        from portal.settlement import split_tap_point

        verify_menu_input()
        video, captured = latest.last
        current = _game_frame(video, initial, seq, screen_log).image
        if (not session.frames or not identity.owns(current) or battle_hud(battle_indicators(current))
                or split_tap_point(session.memory, session.alternate_next, session.frames[-1].image,
                                   current, proposal) != decision.points
                or menu_step.connection != restarts or menu_step.check_menu or not controlled_hand(session, menu_step)
                or latest.error or not frame.captured <= captured <= (now := time.monotonic())
                or now - captured > window.max_age
                or not 0 <= now - session.frames[-1].at <= MENU_MAX_AGE):
            raise NavigationIncomplete("結算或返回按鈕已改變，沒有操作。")
        verify_menu_input()

    def gap_ticket(session):
        if restarts or not reopen or verified_seq != seq or not controlled_hand(session):
            return None
        ticket = screen_log.gap_ticket(seq, restarts)
        return ticket if type(ticket) is int and ticket == seq else None

    def nav_count(key, step=None):
        counts = getattr(screen_log, "counts", None)
        if isinstance(counts, dict):
            if step is not None:
                key += "_done" if step.task.done() else "_pending"
            counts[key] = counts.get(key, 0) + 1

    def reject_next(reason):
        nav_count("nav_next_" + reason)
        raise NavigationIncomplete("未能核對結算續頁，沒有操作。")

    def discard_menu(reason):
        nonlocal menu_step, discarded_request, discarded_result, discarded_hand
        nav_count(reason, menu_step)
        menu_step.review_caption = None
        menu_step.late_caption = None
        session = learning.menu_session
        discarded_result = None
        discarded_hand = False
        if session.phase == 'results' and session.review_source == 'model' and session.alternate_next is None:
            discarded_result = (menu_step, session, runs.started)
        discarded_request = menu_step.discard()
        menu_step = None

    pending = locked_hand = None
    same_hand_blocked = False
    watching=None
    confirmed=cards_at_departure=0
    restarts=past_frames=past_drops=0
    navigation_actions = 0
    recording = getattr(latest, "recording", None)
    track_load = (navigating and trace_selection and runs.limit == 1 and reopen is not None
                  and getattr(args, "pool_guard", False) is True and not hasattr(args, "live_source")
                  and not live_guarded(phone) and phone.screen_log is screen_log and type(screen_log.counts) is dict
                  and type(recording) is tuple and len(recording) == 2 and type(recording[0]) is float
                  and recording[0] <= began and recording[1] == 175)
    rotate = False
    rotating_at = None

    def stamp(key, start=began):
        if track_load:
            screen_log.counts[key] = round((time.monotonic() - start) * 1000)
    rejected_menu = None
    sp_mode=getattr(args,'sp','off')
    from .strategies import STRATEGIES
    strategy=STRATEGIES.get(sp_mode,STRATEGIES['off'])
    sp_lock_until=0.
    unknown_at=None
    assist=None
    if (router and router.agent and router.agent.control and skills and args.execute
            and getattr(args,'identity',None) is not None):
        from .agent_turn import TurnFallback
        assist=TurnFallback(router.agent,stop,clock=time.monotonic)

    def record_play(board, slot, hand, *, native=False, renewed=False):
        nonlocal pending, locked_hand, same_hand_blocked, next_deal, late_probe
        late_probe = None
        next_deal = None
        locked_hand = board.hand
        same_hand_blocked = False
        pending = _PendingPlay(board, slot, hand, last_progress, restarts) if len(board.enabled) == 4 else None
        if pending:
            pending.hand_seq = seq
            pending.native = native
            pending.renewed = renewed

    def low_timer(image, board, ticks):
        if ticks is None and skills:
            ticks = skills.marker_ticks(image, board)
        return _valid_ticks(ticks) and ticks < 2

    def verified_deal(prior, board, ticks):
        if (not board or prior is None and gate.deal_at is None or len(window.items) < 2
                or not navigating or getattr(args, "pool_guard", False) is not True or screen_log is None
                or getattr(phone, "screen_log", None) is not screen_log or type(phone.sequence) is not int or phone.sequence != seq
                or not runs.in_battle or runs.returning or victory or learning.loss_return or entry_session is not None
                or pending or watching or locked_hand is not None or menu_step or learning.menu_session.pending
                or discarded_result or discarded_request and not discarded_request.done()
                or assist and (assist.task or assist.response or assist.watching) or router.counts.get("agentInputs")
                or board.enabled != (1, 2, 3, 4) or low_timer(frame.image, board, ticks)):
            return False
        previous, current = window.items[-2], window.items[-1]
        if (previous.sequence != seq or current.sequence != seq or previous.at >= current.at
                or current.cue != "hand" or current.number != number):
            return False
        if gate.deal_at is not None:
            return previous.cue == "hand" and previous.at == gate.deal_at
        return (prior[:2] == (seq, restarts) and previous.cue == "unknown"
                and _hand_changed(prior[2], board.hand)
                and all(type(n) is int and 1 <= n <= 13 for n in (*prior[2], *board.hand)))

    def unverified(reason, at, no_board=False):
        nonlocal pending
        event(device=phone.name, play='unverified', slot=pending.slot, hand=pending.hand,
              after_ack_ms=round(1000*(at-pending.sent_at)), confirmation_attempts=pending.attempts,
              max_observation_gap_ms=round(1000*pending.max_gap),
              confirmation_stage=CONFIRMATION_STAGES[pending.stage-1] if pending.stage else None,
              same_board_frames=pending.same_board_frames, changed_board_frames=pending.changed_board_frames,
              confirmation_stages=pending.stages, deadline_no_board=no_board,
              confirmation_reconnected=pending.connection != restarts, reason=reason, **pending.tick_stats)
        pending = None
        if assist:
            assist.result(False)

    def read(video,at,n):
        nonlocal cue, first_board, verified_seq, verified_hand, resumed_gap, next_deal, late_return
        nonlocal reward_return
        cue = None
        frame = _game_frame(video, initial, seq, screen_log)
        try:
            board=reader.read(frame.image)
            if board:
                next_deal = None
                verified_seq = None
                if verified_hand is not None and _hand_changed(verified_hand, board.hand):
                    with suppress(Exception):
                        screen_log.invalidate_pair()
                        verified_hand = None
                if resumed_gap:
                    resumed_gap = False
                    with suppress(Exception):
                        screen_log.discard_gap()
            marker=reader.detail.get('marker',0.)
            if board:
                reward_return = None
                if menu_step:
                    menu_step.reward_review = None
            if late_probe and (board or not runs.returning and marker >= .58):
                late_probe.reset()
                late_return = None
                if menu_step:
                    menu_step.late_caption = None
            page=route.match(frame) if not navigating and not board and marker<.58 else None
            cue='hand' if board else page[0] if page else 'unknown'
        finally:
            if screen_log is not None:
                screen_log.remember(frame.image, _failure_phase(runs, None, cue, victory))
        can_play=navigating or runs.home_verified and (not runs.steps or runs.in_battle)
        if router:
            key=(board.hand,board.field,board.enabled) if board else (
                (page[1]['x'],page[1]['y']) if page else ())
            if not window.push(frame.image,at=at,received=time.monotonic(),number=n,
                               sequence=seq,cue=cue,key=key,pts=presentation(video)):
                if navigating:
                    nav_count("nav_window_rejected")
                if pending:
                    pending.next_hand = pending.next_marker = float("inf")
                window.reset()
                return frame,None,marker,None
            if pending and "hand_after" in pending.tick_stats:
                current = getattr(phone, "sequence", None)
                if pending.hand_epoch is None:
                    pending.hand_epoch = window.epoch
                if (pending.connection != restarts or pending.hand_epoch != window.epoch
                        or type(current) is not int or current != seq or seq != pending.hand_seq
                        or not pending.sent_at <= at <= pending.sent_at + 10 or window.items[-1].received >= deadline
                        or board and not confirm_same(pending.board, None, board, None)):
                    pending.next_hand = pending.next_marker = float("inf")
            if menu_step and getattr(menu_step, "next_timing", None):
                row, source_at = menu_step.next_timing
                row.setdefault("neutral_frame_ms", round(1000 * (at - source_at)))
                menu_step.next_timing = None
            if navigating and not board and marker >= .58 and not runs.in_battle and entry_session is None:
                nav_count("nav_weak_marker_no_hand" if marker < .66 else "nav_strong_marker_no_hand")
            board,page=router.playing(board,page,can_play)
            if first_board:
                first_board = first_board.advance(board, window.epoch, at)
        return frame,board if can_play else None,marker,page

    try:
        if navigating:
            event(device=phone.name, round_start=1)
        while time.monotonic()<deadline and not stop.is_set():
            if finished():
                event(device=phone.name,stopped='finish_round',results=runs.finished)
                break
            if not navigating and time.monotonic()-last_progress>=args.idle:
                fail('no_recognized_action' if runs.home_verified else 'home_unverified')
                break
            if time.monotonic()-checked>3:
                await asyncio.to_thread(require_foreground,phone,screen_log)
                checked=time.monotonic()
            timeout=max(.01,min(deadline-time.monotonic(),5 if number else 16))
            fault = None
            if rotate:
                now = time.monotonic()
                if (latest.error or latest.number != number or not 0 <= now-last_frame <= window.max_age
                        or now >= recording[0]+recording[1] or deadline-now < 6):
                    rotate = False
            if not rotate:
                try:
                    number,video,at=await latest.get(number,timeout)
                except (asyncio.TimeoutError,VideoLost) as error:
                    fault = "video_lost" if isinstance(error, VideoLost) else "timeout"
            if rotate or fault:
                if refill_from is not None:
                    raise NavigationIncomplete("回體提示核對期間畫面中斷，沒有重試。")
                first_board = None
                next_deal = None
                return_ack = None
                late_return = None
                reward_return = None
                if late_probe:
                    late_probe.reset()
                ticket = None
                if clear_probe:
                    with suppress(Exception):
                        session = learning.menu_session
                        if (sealed_seq is not None and runs.returning and not runs.in_battle and entry_session is None
                                and runs.started == runs.limit == 1 and not runs.finished and screen_log.round == "1"
                                and session.neutral_return is True and learning.loss_return is False
                                and neutral_ack_matches(session, sealed_seq)):
                            screen_log.note_return_reconnect()
                    with suppress(Exception):
                        ticket = gap_ticket(learning.menu_session)
                    observe_clear(None)
                if time.monotonic()>=deadline or stop.is_set():break
                if rotate:
                    if phone.sequence != seq:
                        raise NavigationIncomplete("入戰前操作序號已變更。")
                    rotating_at = time.monotonic()
                    nav_count("load_rotations")
                    stamp("load_recorded_ms", recording[0])
                else:
                    departure = None
                    budget=2+int((time.monotonic()-began)//180)
                    if not reopen or restarts>=budget or deadline-time.monotonic()<6:
                        raise RuntimeError('No fresh video frames') from None
                    restarts+=1
                    event(device=phone.name, reconnect=restarts, reconnect_reason=fault)
                if screen_log is not None:
                    screen_log.remember(None)
                cue = None
                renewed=await reopen()
                past_frames+=latest.number
                past_drops+=latest.dropped
                if rotate and (renewed is latest or phone.sequence != seq
                               or not rotating_at <= renewed.recording[0] <= time.monotonic()
                               or renewed.recording[1] != recording[1]):
                    raise NavigationIncomplete("入戰前未能確認新畫面來源。")
                latest=renewed
                number=last_frame=0
                window.reset(time.monotonic(),reconnect=True)
                if ticket is not None:
                    with suppress(Exception):
                        if type(current := phone.sequence) is int and current == ticket:
                            screen_log.resume_gap(ticket, restarts)
                            resumed_gap = True
                if learning:
                    if menu_step:
                        discard_menu("nav_discard_reconnect")
                    if navigating:
                        first_next = None
                        if observer.entry_extended:
                            observer.end_hud(learning.memory, "resumed", battle=False)
                        observer = ScreenObserver(hud_until=observer.hud_until)
                        if battle_tick:
                            battle_tick(None)
                        if rotate:
                            learning.menu_session.predicted = None
                        else:
                            learning.menu_session.discard_frames()
                    else:
                        learning.reset()
                    first_miss = outcome_sample = previous_menu = None
                    if outcome_task:
                        outcome_task.cancel()
                        outcome_task=None
                    if not navigating:
                        runs.permit=False
                        if not (runs.in_battle or runs.returning):
                            runs.home_verified=runs.entered_menu=False
                if router:
                    router.reset_unknown()
                unknown_at=None
                gate.previous=gate.last_y=None
                runs.still=runs.since=None
                rotate = False
                continue
            if at-last_frame<.065:
                continue
            if screen_log is not None:
                if at < window.fence:
                    continue
                if at - max(last_frame, window.fence) > window.gap:
                    first_miss = outcome_sample = previous_menu = None
            if last_frame and at-last_frame>.65:
                gate.previous=None
            last_frame=at
            tick=time.monotonic()
            prior_deal = next_deal
            frame,board,marker,page=read(video,at,number)
            observed+=1
            if refill_from is not None:
                if (seq != initial.seq + navigation_actions or type(phone.sequence) is not int or phone.sequence != seq
                        or phone.screen_log is not screen_log or screen_log.refill_done_from != refill_from
                        or not navigation_actions and (board or marker >= .58)):
                    raise NavigationIncomplete("回體提示核對期間出現其他操作或戰鬥。")
                if board:
                    refill_from = refill_view = None
            if track_load and not restarts and window.items and window.items[-1].number == number:
                if rotating_at is not None:
                    if "load_resume_ms" not in screen_log.counts:
                        stamp("load_resume_ms", rotating_at)
                elif (not board and not runs.started and not runs.finished and not runs.in_battle and not runs.returning
                      and not learning.battle_seen and not learning.loss_return and not victory and entry_session is None
                      and not count and not pending and not watching and locked_hand is None and menu_step is None
                      and not discarded_result and (not discarded_request or discarded_request.done())
                      and not (assist and (assist.task or assist.response or assist.watching))
                      and not router.counts.get("agentInputs") and screen_log.round == "1"
                      and not getattr(screen_log, "seek_shortage", False) and type(phone.sequence) is int
                      and phone.sequence == frame.seq == seq and not stop.is_set() and not finished()):
                    with suppress(Exception):
                        rotate = observer.loading(window, frame.image, learning.menu_session, identity, battle_indicators, seq)
                    if rotate:
                        continue
            win_return = (navigating and learning.menu_session.phase == 'results'
                          and learning.menu_session.win_confirmed and learning.menu_session.pending is not None)
            if navigating and (runs.returning or win_return) and board:
                raise NavigationIncomplete("結算返回期間出現手牌，沒有操作。")
            if navigating and battle_tick and (board or runs.in_battle or entry_session is not None):
                battle_tick(at, local=not menu_step or learning.menu_session.review_source == "local")
            if clear_probe and runs.in_battle and not win_return:
                if board or pending:
                    observe_clear(at)
                    if caption_stats:
                        caption_stats.close(board, pending)
                elif window.items:
                    sampled = observe_clear(at, frame.image)
                    if sampled is True and late_probe and not menu_step and marker < .58:
                        try:
                            if late_probe.seq == seq and controlled_hand(learning.menu_session):
                                late_probe.sample(window.items[-1], frame.image, battle_indicators,
                                                  getattr(screen_log, "reward_bands", None),
                                                  getattr(screen_log, "result_sample", None))
                            else:
                                late_probe.reset()
                        except Exception:
                            late_probe = None
                if trace_selection and cue == "hand" and not board:
                    with suppress(Exception):
                        screen_log.clear_reward()
                        screen_log.clear_result_pair()
            menu_blocked = board is not None or marker >= .58
            if navigating and runs.returning:
                session = learning.menu_session
                if session.neutral_epoch == -1 and at - window.fence <= window.gap:
                    session.neutral_epoch = window.epoch
                if menu_step and menu_step.next_until is not None:
                    until, menu_step.next_until = menu_step.next_until, None
                    if (window.items and not menu_blocked and session.neutral_epoch == menu_step.next_epoch
                            and window.epoch == menu_step.next_epoch + 1 and at <= until):
                        if not first_next or first_next[0] != seq or seq != menu_step.seq or not session.frames:
                            reject_next("guard")
                        if battle_hud(battle_indicators(session.frames[-1].image)):
                            reject_next("hud")
                        session.neutral_epoch = window.epoch
                if menu_step and session.neutral_epoch == window.epoch != menu_step.next_epoch:
                    if not identity.owns(frame.image):
                        reject_next("identity")
                    if battle_hud(battle_indicators(frame.image)):
                        reject_next("hud")
                if not window.items or menu_blocked or session.neutral_epoch != window.epoch:
                    session.neutral_epoch = None
            check_menu = navigating and (.58 <= marker < .66 or menu_step is not None and menu_step.check_menu)
            if (navigating and (runs.returning or win_return) and menu_step and menu_step.task.done()
                    and menu_step.task.result().choice == ('finish' if runs.returning else 'victory')
                    and not board and marker < .66):
                check_menu = menu_blocked = False
            if check_menu and not board and marker < .66 and (win_return or not runs.in_battle and entry_session is None):
                if menu_step and menu_step.task.done() and menu_step.task.result().choice == "stop":
                    raise NavigationIncomplete("Agent 回報無法完成目前目標。")
                frames = learning.menu_session.frames
                if menu_step:
                    menu_step.check_menu = True
                check = "reject" if menu_step and not frames else observer.menu_check(
                    window, frame.image, identity, battle_indicators, frames[-1] if menu_step else None)
                if check == "confirmed" and menu_step and menu_step.task.done() and learning.menu_session.replay is None:
                    if not menu_step.matches(frames[-1], frame.image):
                        check = "reject_target"
                nav_count("nav_menu_" + check)
                if check == "wait_identity":
                    late_return = None
                    reward_return = None
                    if menu_step:
                        menu_step.reward_review = None
                if check.startswith("wait"):
                    continue
                menu_blocked = check != "confirmed"
                if menu_blocked and menu_step and frames:
                    source = menu_pixels(frames[-1].image)
                    if rejected_menu is not None and same_menu(rejected_menu, source):
                        discarded_request = menu_step.discard()
                        menu_step = None
                        raise NavigationIncomplete("相同選單再次無法核實，未送出操作。")
                    rejected_menu = source
            if navigating and menu_blocked:
                if menu_step:
                    discard_menu("nav_discard_board" if board else "nav_discard_marker")
                session = learning.menu_session
                if board:
                    discarded_hand = True
                    learning.recheck_return = False
                    observer.end_hud(learning.memory, "hands", battle=runs.in_battle or entry_session is not None)
                    observer = ScreenObserver()
                    session.finish_wait('battle')
                if board and not runs.in_battle:
                    rejected_menu = None
                    if departure is not None:
                        step, ack, connection, header = departure
                        departure = None
                        with suppress(Exception):
                            owner = entry_session or session
                            if (not runs.started and not runs.finished and not runs.returning
                                    and owner.phase == "event_run" and owner.pending is step and not step.detour
                                    and connection == restarts and type(phone.sequence) is int
                                    and phone.sequence == frame.seq == seq == ack == step.tap_ack[0]
                                    and step.sent_at < at and phone.screen_log is screen_log is learning.screen_log
                                    and learning.identity is identity):
                                entered_departure = ack, header
                    measure = (not runs.started and runs.limit == 1 and getattr(screen_log, "trace_selection", False) is True
                               and getattr(screen_log, "round", None) == "1" and type(getattr(screen_log, "usage", None)) is dict
                               and "first_board_samples" not in screen_log.usage.get("1", {}))
                    if measure:
                        start = time.monotonic()
                    await asyncio.to_thread((entry_session or session).observed, 'battle')
                    if measure:
                        first_board = _FirstBoard(screen_log.usage.setdefault("1", {}), board, window.epoch,
                                                  at, start, time.monotonic())
                    entry_session = None
                    gate = Gate()
                    sp_lock_until = 0.
                    battle_seq = seq
                    runs.started += 1
                    runs.in_battle = True
                    learning.battle_seen = True
                    event(device=phone.name, page='depart', started=runs.started)
                if runs.in_battle and not win_return and session.phase and (board or not (session.waiting or session.battle_wait)):
                    session.progress()
            if discarded_result and discarded_request.done() and (discarded_hand or not menu_blocked and window.items):
                step, owner, started = discarded_result
                task = discarded_request
                discarded_result = discarded_request = None
                if not task.cancelled() and task.exception() is None and task.result().choice == 'defeat':
                    if (discarded_hand or owner is not learning.menu_session or step.task is not task
                            or not runs.in_battle or entry_session is not None or started != runs.started
                            or started != runs.finished + 1 or step.seq != seq or getattr(task.result(), "points", ())):
                        raise NavigationIncomplete("戰敗訊號與本輪狀態不符，停止核對。")
                    menu_step = step
            if getattr(args, "pool_guard", False) and page and page[0] in (
                    "start", "startup_retry", "startup_timeout"):
                fail("session_conflict")
                break
            consult_phase = None
            if screen_log is not None and not window.items:
                first_miss = outcome_sample = previous_menu = None
            if learning and not navigating and window.items:
                sample = window.items[-1]
                review_rewards = False
                if window.stable(time.monotonic()) and (board or page and runs.allowed(page)):
                    learning.observed(sample.cue)
                    if screen_log is not None:
                        screen_log.known()
                        consulted = False
                if outcome_task and (board or marker>=.58 or outcome_task.done()):
                    if not outcome_task.done():
                        outcome_task.cancel()
                    elif not board and marker<.58 and runs.in_battle and not victory:
                        learning.outcome_label=outcome_task.result()
                        if learning.outcome_label == 'rewards':
                            review_rewards = runs.started == runs.finished + 1 and confirmed > cards_at_departure
                            learning.outcome_label = None
                        if not learning.outcome_label and first_miss is None:
                            first_miss = outcome_sample
                        if getattr(args, "pool_guard", False) and learning.outcome_label=="session_conflict":
                            fail("session_conflict")
                            break
                    outcome_task=None
                    outcome_sample = None
                if first_miss is not None:
                    if (sample.cue != 'unknown' or marker >= .58 or sample.sequence != first_miss.sequence
                            or cv.absdiff(sample.pixels, first_miss.pixels).mean() > 5):
                        first_miss = previous_menu = None
                    elif at - first_miss.at > 10:
                        previous_menu = None
                if (not board and not page and marker<.58
                        and (discarded_request is None or discarded_request.done())
                        and (review_rewards or learning.ready(window,time.monotonic(),runs))):
                    can_consult = (not navigating and screen_log is not None and not consulted and sample.cue == 'unknown'
                                   and frame.package == PACKAGE and (frame.width, frame.height) == (1080, 2400)
                                   and runs.home_verified and not runs.permit and not pending and not watching
                                   and not outcome_task and not learning.outcome_label)
                    if (not review_rewards and can_consult and first_miss is not None and at - first_miss.at >= 5
                            and identity.owns(frame.image)):
                        consult_phase = ('results' if victory or runs.returning else
                                         'battle' if runs.in_battle else 'menu')
                    elif runs.in_battle and not victory and not review_rewards:
                        if not outcome_task and not learning.outcome_label:
                            if screen_log is not None and not consulted:
                                outcome_sample = sample
                            outcome_task=asyncio.create_task(asyncio.to_thread(learning.read_outcome,frame))
                    else:
                        def cancelled_probe():
                            return stop.is_set() or finished() or time.monotonic()>=deadline
                        await asyncio.to_thread(learning.probe, frame, runs, victory or review_rewards,
                                                lambda: require_foreground(phone, screen_log), cancelled_probe)
                        if screen_log is not None and not consulted:
                            if getattr(learning, 'candidate', None):
                                first_miss = previous_menu = None
                            elif first_miss is None:
                                first_miss = sample
                                if (can_consult and not runs.in_battle and not victory and not runs.returning
                                        and not cancelled_probe() and identity.owns(frame.image)):
                                    previous_menu = frame.image.copy()
                        window.reset(time.monotonic())
                        gate.previous=gate.last_y=None
                        continue
            if (router and not learning and window.items and window.items[-1].cue=='unknown' and marker<.58
                    and not runs.in_battle and not runs.returning):
                if unknown_at is None:
                    unknown_at=at
                elif at-unknown_at>5 and at-last_progress>12:
                    def verify():
                        return (args.execute and runs.home_verified and runs.entered_menu
                                and not runs.permit and not finished() and
                                verified_menu(phone,getattr(args,'identity',None),frame.image,stop))
                    plan=await asyncio.to_thread(router.recover,frame.image,verify=verify)
                    if isinstance(plan,Proposal):
                        proposal=plan
                        def known(item):
                            return bool(reader.read(item.image) or reader.detail.get('marker',0)>=.58
                                        or route.match(item))
                        def cancelled():
                            return (stop.is_set() or finished() or time.monotonic()>=deadline
                                    or time.monotonic()-last_progress>=args.idle or count>=args.limit)
                        plan,seq=await asyncio.to_thread(
                            router.agent.apply_menu,proposal,phone=phone,sequence=seq,
                            identity=args.identity,cancelled=cancelled,known=known)
                        if proposal.trace.acknowledged:
                            count+=1
                            last_progress=time.monotonic()
                            if count>=args.limit:
                                break
                        if plan=='stop':
                            fail('recovery_unverified')
                            break
                    event(device=phone.name,recovery=plan)
                    if plan=='stop':
                        fail('unknown_screen')
                        break
                    if plan=='wait':
                        until=min(deadline,time.monotonic()+3)
                        while time.monotonic()<until and not stop.is_set() and not finished():
                            await asyncio.sleep(.1)
                    unknown_at=time.monotonic()
                    window.reset(unknown_at)
                    gate.previous=gate.last_y=None
                    continue
            else:
                unknown_at=None
            if not navigating and runs.steps and runs.in_battle and not board and not victory:
                outcome=route.outcome(frame)
                if outcome and router and router.decide(outcome).handler!='results':
                    outcome=None
                if outcome=='defeat':
                    fail('defeat')
                    break
                if outcome=='clear':
                    victory=True
                    if screen_log is not None:
                        screen_log.known()
                        first_miss = previous_menu = consult_phase = None
                        consulted = False
                    event(device=phone.name,victory=runs.started)
            if consult_phase:
                now = time.monotonic()
                if stop.is_set() or finished() or now >= deadline or now-at > window.max_age:
                    continue
                from portal.vmos_unknown import consult
                frame.captured, frame.received = at, sample.received
                if consult_phase == 'menu' and previous_menu is not None:
                    decision = await asyncio.to_thread(
                        consult, phone, frame, identity, screen_log, phase=consult_phase,
                        previous=previous_menu, elapsed_ms=int((at - first_miss.at) * 1000),
                        last_action=getattr(learning, 'last_action', None))
                else:
                    decision = await asyncio.to_thread(consult, phone, frame, identity, screen_log, phase=consult_phase)
                first_miss = previous_menu = None
                consulted = True
                if decision != 'wait':
                    fail('unknown_screen')
                    break
                number = latest.number
                window.reset(time.monotonic())
                gate.previous = gate.last_y = None
                continue
            retry=runs.retry_state(page,at)
            if retry=='exhausted':
                fail('login_unavailable')
                break
            if retry=='wait' or not runs.allowed(page) or not runs.ready(frame,page,at):
                page=None
            played_slot=None
            observed_ms = None
            if pending:
                prior,slot,sent_at=pending.board,pending.slot,pending.sent_at
                usable = not router or bool(window.items)
                fresh = usable and pending.connection == restarts and tick < deadline and 0 <= tick - at <= window.max_age
                expired = False
                tick_sample = None
                if board and at > sent_at:
                    same_board = confirm_same(prior, None, board, None)
                    if fresh and at <= sent_at + 10 and "tick_samples" in pending.tick_stats:
                        current = getattr(phone, "sequence", None)
                        if type(current) is int and current == seq == frame.seq == pending.hand_seq:
                            observed_ms = round(1000 * (at - sent_at))
                    if same_board:
                        pending.same_board_frames += 1
                        if observed_ms is not None:
                            pending.tick_stats["last_same_ms"] = observed_ms
                            after = pending.tick_stats.get("hand_after")
                            if (after and pending.next_hand < float("inf") and after[0][0] < observed_ms
                                    and after[0][1:] == ["unknown", True, False]):
                                pending.tick_stats.setdefault("first_return_ms", observed_ms)
                        value = skills.ticks(frame.image, board) if skills else None
                        expired = bool(value == 0)
                        if fresh:
                            tick_sample = value
                            pending.observe_marker(at, skills, frame.image, board)
                    else:
                        pending.changed_board_frames += 1
                if usable or at-sent_at>10:
                    pending.observe(at, tick_sample)
                if at-sent_at>10 or expired:
                    unverified('timer_elapsed' if expired else 'no_confirmation', at, usable and not board)
                elif usable and at>=sent_at and not board and pending.played(reader,frame.image,at if fresh else None):
                    confirmed+=1
                    if (fresh and pending.native and pending.hand_seq == seq and navigating
                            and type(getattr(phone, "sequence", None)) is int and phone.sequence == seq):
                        if pending.renewed:
                            nav_count("deal_verified")
                        next_deal = seq, restarts, prior.hand
                    if confirmed == 1:
                        stamp("first_verified_ms")
                    stamp("last_verified_ms")
                    played_slot=slot
                    caption_stats = None
                    if clear_probe and runs.in_battle and pending.connection == restarts:
                        observe_clear(at, played=True)
                        verified_seq = seq
                        verified_hand = prior.hand
                    if trace_selection and runs.started == runs.limit == 1:
                        with suppress(Exception):
                            caption_row = screen_log.start_caption_stats()
                            if type(caption_row) is dict and pending.connection == restarts:
                                caption_stats = _CaptionStats(caption_row, prior.hand, restarts)
                                if (fresh and verified_seq == pending.hand_seq == seq and not live_guarded(phone)
                                        and type(phone.sequence) is int and phone.sequence == seq):
                                    late_probe = _LateCaption(seq, restarts)
                    stats = dict(hand=pending.hand, **pending.tick_stats) if pending.tick_stats else {}
                    event(device=phone.name,play='seen_on_field',slot=slot,
                          after_ack_ms=round(1000*(at-sent_at)), **stats)
                    pending = locked_hand = None
                    if assist:
                        assist.result(True,image=frame.image,anchor=prior.y,window=window,
                                      elapsed=round(1000*(at-sent_at)))
            if watching:
                result=watching.update(at,banner=skills.cast_banner(frame.image),
                                       played_slot=played_slot)
                if result:
                    event(device=phone.name,sp_result=result,slot=watching.slot)
                    watching=None
            if board and at<sp_lock_until:
                continue
            ticks=skills.ticks(frame.image,board) if skills and board else None
            ready=gate.update(board,marker,at,page,full_timer=(ticks or 0)>=6,
                              verified_deal=verified_deal(prior_deal, board, ticks))
            deal_at = gate.deal_at
            deal_epoch = window.epoch
            if deal_at == at:
                nav_count("deal_reset")
            gate_ready = ready
            if ready and board and locked_hand is not None and not _hand_changed(locked_hand, board.hand):
                gate.unsent(board)
                ready = False
                if not same_hand_blocked:
                    nav_count('same_hand_blocked')
                    same_hand_blocked = True
                    if pending and observed_ms is not None and board.hand == locked_hand:
                        pending.tick_stats.update(blocked_ms=observed_ms, blocked_same_board=same_board)
                        if _valid_ticks(ticks):
                            pending.tick_stats["blocked_ticks"] = ticks
            if caption_stats and board and runs.in_battle and not win_return:
                caption_stats.checked(ready)
                caption_stats.observe_gate(board, window, restarts, gate.board_rejection, gate_ready, ready)
            if first_board:
                first_board.checked(ready)
            if navigating and not menu_blocked:
                if not window.items:
                    continue
                session = learning.menu_session
                in_round = runs.in_battle or entry_session is not None
                frame.number, frame.captured = number, at
                if not menu_step:
                    if discarded_result or discarded_request and not discarded_request.done():
                        continue
                    discarded_request = None
                    initial_review = (trace_selection and getattr(screen_log, "round", None) == "1"
                                      and runs.limit == 1 and not runs.started and not in_round and not runs.returning
                                      and not navigation_actions and pending is None and watching is None)
                    if not await observer.review(window.items[-1], frame.image, session, learning.memory,
                                                 battle=in_round, hud=battle_indicators, initial=initial_review,
                                                 previous_frame=window.items[-2] if len(window.items) > 1 else None):
                        continue
                    await asyncio.to_thread(require_foreground, phone, screen_log)
                    checked = time.monotonic()
                    if screen_log is not None:
                        if in_round or runs.returning:
                            screen_log.review_motion = observer.motion
                        else:
                            screen_log.review_motion = None
                            with suppress(Exception):
                                facts = window.facts()
                                if (facts["frames"] >= 2 and window.items[-1].number == frame.number
                                        and window.items[-2].sequence == window.items[-1].sequence == frame.seq):
                                    screen_log.review_motion = facts["motion"] == "moving"
                    session.single_battle = (runs.in_battle and runs.started == runs.limit == 1
                                             and getattr(screen_log, "round", None) == "1")
                    if refill_from is not None and navigation_actions:
                        if not learning.refill_closed(frame.image, refill_view):
                            raise NavigationIncomplete("未確認完成提示已關閉，沒有重按。")
                        refill_from = refill_view = None
                    if refill_from is not None:
                        if not initial_review or refill_view is not None or check_menu or restarts:
                            raise NavigationIncomplete("未能核實首次回體提示，沒有重試。")
                        request, refill_view = await asyncio.to_thread(learning.refill_request, initial.image, frame, deadline)
                    else:
                        session.split_eligible = (session.single_battle and not check_menu and not board and marker < .58
                                                  and not live_guarded(phone) and controlled_hand(session))
                        request = await asyncio.to_thread(learning.request, frame, in_round, deadline)
                    if request and not stop.is_set() and not finished() and (requested := time.monotonic()) < deadline:
                        ack, return_ack = return_ack, None
                        if (ack and runs.returning and not in_round and not learning.recheck_return
                                and session.neutral_return and not learning.loss_return and session.phase == "loss_return"
                                and session.pending is ack[0] and session.review_source == "model"
                                and type(current := getattr(phone, "sequence", None)) is int
                                and current == seq == frame.seq == ack[1]
                                and len(session.frames) == 1 and session.frames[-1].seq == number and not session.duplicates):
                            if requested < observer.review_at < deadline:
                                nav_count("nav_return_deferred")
                                session.frames.pop()
                                observer.transition_until = observer.review_at
                                continue
                            nav_count("nav_return_expired")
                        late_snapshot = None
                        if late_probe:
                            with suppress(Exception):
                                sample = late_probe.take(restarts)
                                if sample and late_probe.seq == seq and controlled_hand(session):
                                    late_snapshot = sample
                        menu_step = MenuStep(seq, request)
                        menu_step.connection = restarts
                        menu_step.review_caption = None
                        menu_step.late_caption = None
                        menu_step.next_epoch = window.epoch
                        followup = (session.neutral_return and session.review_source == "local" and session.learned
                                    and session.learned.choice == "tap" and not check_menu)
                        menu_step.next_until = requested if followup else None
                        if (followup and trace_selection and clear_probe and runs.started == runs.limit == 1
                                and getattr(screen_log, "round", None) == "1" and type(screen_log.usage) is dict):
                            row = screen_log.usage.setdefault("1", {})
                            if "neutral_request_ms" not in row:
                                row["neutral_request_ms"] = round(1000 * (requested - at))
                                menu_step.next_timing = (row, at)
                        if clear_probe and runs.started == runs.limit == 1 and session.phase == "results":
                            with suppress(Exception):
                                if identity.owns(frame.image):
                                    menu_step.review_epoch = window.epoch
                                    menu_step.review_caption = screen_log.caption_at_review(window.epoch)
                                    if late_snapshot and menu_step.review_caption == ("no_play", None):
                                        menu_step.late_caption = late_snapshot
                                    if (trace_selection and not session.pending and session.frames and frame.seq == seq
                                            and session.frames[-1].seq == frame.number and session.frames[-1].at == frame.captured):
                                        menu_step.reward_review = session.frames[-1]
                                        screen_log.review_reward(seq, restarts, window.epoch, menu_step.reward_review)
                        menu_step.check_menu = bool(check_menu)
                    continue
                if not menu_step.task.done():
                    continue
                proposal = menu_step.task.result()
                if refill_from is not None:
                    if (menu_step.connection != restarts or menu_step.check_menu
                            or not session.frames or not 0 < at - session.frames[-1].at <= MENU_MAX_AGE):
                        raise NavigationIncomplete(REFILL_DISMISSALS["dismiss_frame"])
                    rejection = learning.refill_tap_rejection(frame.image, refill_view, proposal)
                    if rejection is not None:
                        raise NavigationIncomplete(REFILL_DISMISSALS[rejection])
                if session.neutral_return:
                    if proposal.choice == 'tap':
                        if (not runs.returning or session.neutral_epoch != window.epoch or menu_step.check_menu
                                or session.review_source != "local" or proposal is not session.learned
                                or not session.frames or not session.pending or not first_next or first_next[0] != seq):
                            if session.review_source == "local":
                                reject_next("gap" if session.neutral_epoch != window.epoch != menu_step.next_epoch else "guard")
                            raise NavigationIncomplete("未能核對結算續頁，沒有操作。")
                        check = observer.menu_check(window, frame.image, identity, battle_indicators, session.frames[-1])
                        if check.startswith("wait"):
                            continue
                        session.neutral_epoch = None
                        if check != "confirmed":
                            reject_next("changed" if check == "reject_changed" else "menu")
                        point = next_page_point(session, frame.image, learning.memory)
                        if not point or point != proposal.points:
                            reject_next("point")
                        proposal = replace(proposal, points=point)
                    elif proposal.choice == 'wait':
                        session.neutral_waits += 1
                        if session.neutral_waits >= 3 or session.neutral_waits >= 2 and session.duplicates:
                            raise NavigationIncomplete("勝負未定，結算沒有進展。")
                    elif proposal.choice != 'finish':
                        raise NavigationIncomplete("勝負未定，返回期間不再操作。")
                if win_return and menu_step.check_menu and proposal.choice == 'tap':
                    raise NavigationIncomplete("結算返回期間出現戰鬥標記，沒有操作。")
                returned = (runs.returning and proposal.choice == 'finish' or in_round and proposal.choice == 'victory')
                if learning.recheck_return and not returned:
                    raise NavigationIncomplete("覆核仍未確認返回選單，沒有操作。")
                if returned:
                    proven = (learning.loss_return or session.neutral_return if runs.returning
                              else session.phase == 'results' and session.win_confirmed)
                    if (not proven or not session.pending or session.pending.action != 'tap'
                            or not session.frames or not session.before
                            or same_menu(session.before.image, session.frames[-1].image)
                            or same_menu(menu_pixels(session.before.image), menu_pixels(session.frames[-1].image))):
                        raise NavigationIncomplete("沒有確認結算已離開。")
                    neutral = session.neutral_return is True and learning.loss_return is False
                    loss = learning.loss_return is True and session.neutral_return is False
                    single_finish = (runs.returning and (neutral or loss)
                                     and proposal.choice == "finish" and not getattr(proposal, "points", ())
                                     and runs.started == runs.limit == 1 and getattr(screen_log, "round", None) == "1")
                    check = observer.menu_check(window, frame.image, identity, battle_indicators,
                                                session.frames[-1], returning=True, neutral_finish=single_finish)
                    if check == "motion_confirmed":
                        nav_count("nav_menu_motion_confirmed")
                        check = "confirmed"
                    nav_count("nav_menu_" + check)
                    if check == "wait_identity":
                        late_return = None
                        reward_return = None
                    if check.startswith("wait"):
                        continue
                    if check != "confirmed":
                        if learning.recheck_return:
                            raise NavigationIncomplete("未核實結算後返回的選單。")
                        learning.recheck_return = True
                        session.discard_frames()
                        observer = ScreenObserver()
                        menu_step = None
                        continue
                    verify_menu_input()
                    stamp("return_confirmed_ms")
                    if entered_departure is not None and runs.started == runs.limit == 1:
                        learning.departure = entered_departure
                    if single_finish and neutral and session.pending.source in (RESULTS_GOAL, "loss_return"):
                        with suppress(Exception):
                            screen_log.note_pair_return(seq - int(session.pending.source == "loss_return"), restarts)
                            if (late_return and session.pending is late_return[0] and seq == late_return[1]
                                    and restarts == late_return[2] and neutral_ack_matches(session, seq)
                                    and type(phone.sequence) is int and phone.sequence == seq):
                                screen_log.late_caption = late_return[3]
                        if reward_return:
                            with suppress(Exception):
                                first_seq, connection, first_step, before, current = reward_return
                                if (connection == restarts and neutral_ack_matches(session, first_seq)
                                        and (session.pending is first_step or session.pending.source == "loss_return")
                                        and type(phone.sequence) is int and phone.sequence == seq):
                                    learning.reward_frames = first_seq, before, current
                            reward_return = None
                    if single_finish and neutral and neutral_proof:
                        first_seq, connection, key, source, vector, row = neutral_proof
                        if (restarts == connection and neutral_ack_matches(session, first_seq)
                                and (row is None or session.pending.source == RESULTS_GOAL
                                     and session.pending.replay is None and seq == first_seq)):
                            confirm_neutral_next(learning.memory, screen_log, key, source, vector, row=row)
                    if learning.loss_return or (runs.in_battle and learning.battle_seen and entry_session is None
                                                and runs.started == runs.finished + 1):
                        confirm_return_menu(learning.memory, session)
                    learning.recheck_return = False
                alternate_next = session.alternate_next is not None and proposal.choice == "tap"
                if alternate_next and (not identity or not identity.owns(frame.image)):
                    raise NavigationIncomplete("未能核對結算角色，沒有操作。")
                if session.split_results is True and (not controlled_hand(session, menu_step) or menu_step.connection != restarts
                        or menu_step.check_menu or board or marker >= .58 or not session.frames
                        or not 0 < at - session.frames[-1].at <= MENU_MAX_AGE):
                    raise NavigationIncomplete("無法確認同一局的結算，沒有操作。")
                decision = session.accept(proposal)
                if decision.choice == 'stop':
                    raise NavigationIncomplete("Agent 回報無法完成目前目標。")
                if runs.returning:
                    if decision.choice == 'finish':
                        runs.returning = False
                        learning.loss_return = False
                        runs.finished += 1
                        if session.neutral_return and session.pending.source == "loss_return":
                            learning.memory.count("neutral_next_returned")
                        outcome = dict(outcome_unknown=True) if session.neutral_return else dict(loss_returned=True)
                        event(device=phone.name, returned='menu', results=runs.finished, **outcome)
                        break
                    if decision.choice == 'tap' and not session.neutral_return:
                        if (decision.target not in ('次へ', 'つぎへ', '戻る', 'ホームへ', 'メニューへ', 'NEXT')
                                or not decision.target_box or not session.frames
                                or at - session.frames[-1].at > MENU_MAX_AGE
                                or not menu_step.matches(session.frames[-1], frame.image)):
                            raise NavigationIncomplete("未能核對戰敗結算的返回按鈕，沒有操作。")
                    elif decision.choice not in ('wait', 'tap'):
                        raise NavigationIncomplete("戰敗後僅可返回選單，沒有操作。")
                if decision.choice == 'defeat':
                    verify_menu_input()
                    if not runs.in_battle or entry_session is not None or runs.started != runs.finished + 1:
                        raise NavigationIncomplete("未能核對本輪已入戰，沒有記錄戰敗。")
                    runs.in_battle = False
                    runs.returning = True
                    learning.battle_seen = False
                    learning.loss_return = True
                    learning.menu_session = MenuSession(clock=session.clock)
                    observer = ScreenObserver()
                    pending = watching = locked_hand = None
                    event(device=phone.name, defeat=runs.started)
                elif decision.choice == 'finish' and not in_round:
                    rejected_menu = None
                    entry_session = session
                    observer = ScreenObserver()
                    event(device=phone.name, entered_battle=True)
                    learning.menu_session = MenuSession(clock=session.clock)
                elif decision.choice == 'victory' and in_round:
                    observer = ScreenObserver()
                    if entry_session is not None:
                        await asyncio.to_thread(entry_session.observed, 'battle')
                        entry_session = None
                        runs.started += 1
                    await asyncio.to_thread(session.observed, 'menu')
                    session.progress()
                    event(device=phone.name, victory=runs.started)
                    runs.in_battle = False
                    learning.battle_seen = False
                    pending = watching = locked_hand = None
                    runs.finished += 1
                    event(device=phone.name, returned='menu', results=runs.finished)
                    if runs.finished >= runs.limit or finished():
                        event(device=phone.name, stopped='run_limit' if runs.finished >= runs.limit
                              else 'finish_round', results=runs.finished)
                        break
                    if not await asyncio.to_thread(learning.checkpoint, stop):
                        cancel = stop.stop if isinstance(stop, SessionGuard) else stop
                        cancel.set()
                        break
                    if finished():
                        event(device=phone.name, stopped='finish_round', results=runs.finished)
                        break
                    event(device=phone.name, round_start=runs.finished + 1)
                elif decision.choice in ('tap', 'swipe', 'back'):
                    if session.result_tap == "neutral" and (not runs.in_battle or not learning.battle_seen
                            or entry_session is not None or runs.started != runs.finished + 1 or menu_step.check_menu):
                        raise NavigationIncomplete("未能確認當局已入戰或已結算，沒有操作。")
                    if decision.choice == "tap" and (session.replay is not None or getattr(session, "phase", None) == "results"):
                        if session.central_next and not identity.owns(frame.image):
                            session.central_next = None
                        decision = await asyncio.to_thread(session.live_tap, decision, frame.image)
                        if decision is None:
                            nav_count("nav_live_tap_rejected")
                            if session.split_results is True:
                                raise NavigationIncomplete("未能核對唯一的免費返回按鈕，沒有操作。")
                            menu_step = None
                            continue
                    verify_menu_input()
                    action = menu_step.action(decision)
                    before_input = verify_live_menu_input if live_guarded(phone) else verify_menu_input
                    if session.split_results is True:
                        before_input = verify_split_input
                    if refill_from is not None:
                        before_input = verify_refill_input
                    if (runs.limit == 1 and session.phase == "event_run"
                            and getattr(screen_log, "seek_shortage", False) is True):
                        try:
                            allowed = identity.owns(frame.image) and await asyncio.to_thread(
                                learning.shortage_input_allowed, frame.image, action)
                        except Exception:
                            allowed = False
                        if allowed is not True:
                            raise NavigationIncomplete("未核對體力或出發操作，沒有操作。")
                        verify_menu_input()
                        before_input = verify_shortage_input
                    seq = await guarded_input(phone, action, frame, before_input=before_input)
                    if session.result_tap == "neutral" and session.central_next:
                        neutral_proof = (seq, restarts, session.central_next[0], session.review_source, session.vector, None)
                    elif (session.result_tap == "neutral" and alternate_next and session.alternate_teacher
                          and seq == frame.seq + 1 == menu_step.seq + 1 and menu_step.connection == restarts):
                        key, _, row = session.alternate_teacher
                        neutral_proof = (seq, restarts, key, session.review_source, session.vector, row)
                    if session.neutral_return and session.phase == "loss_return":
                        if menu_step.next_epoch != window.epoch:
                            nav_count("nav_next_rechecked")
                        learning.memory.count("neutral_next_sent")
                        if (trace_selection and clear_probe and runs.started == runs.limit == 1 and seq == first_next[0] + 1
                                and type(getattr(screen_log, "usage", None)) is dict):
                            screen_log.usage.setdefault("1", {}).update(
                                neutral_from_x=first_next[1], neutral_from_y=first_next[2],
                                neutral_to_x=action["x"] // 2, neutral_to_y=action["y"] // 2, neutral_next_seq=seq)
                        first_next = None
                    late_tap = late_return = None
                    reward_owned = False
                    if (menu_step.review_caption is not None and session.phase == "results"
                            and decision.choice == "tap" and session.result_tap == "neutral"):
                        with suppress(Exception):
                            if identity.owns(frame.image):
                                reward_owned = trace_selection
                                stamp("neutral_review_ms")
                                sealed = screen_log.seal_caption(menu_step.review_caption,
                                                                 menu_step.review_epoch != window.epoch,
                                                                 seq=seq, connection=restarts)
                                if sealed is True:
                                    sealed_seq = seq
                                elif (sealed is False and menu_step.late_caption and menu_step.connection == restarts
                                      and seq == menu_step.seq + 1 and type(phone.sequence) is int and phone.sequence == seq):
                                    late_tap = menu_step.late_caption
                    if refill_from is not None:
                        await asyncio.to_thread(session._local, "tap", "acknowledged")
                        session.progress()
                    else:
                        await asyncio.to_thread(session.acknowledge, decision)
                    if session.neutral_return:
                        if (session.pending and session.pending.action == "tap" and seq == frame.seq + 1
                                and ((session.phase == "loss_return" and session.pending.source == "loss_return")
                                     or (session.phase == "results" and session.single_battle
                                         and session.pending.source == RESULTS_GOAL))):
                            return_ack = (session.pending, seq)
                            if late_tap and session.pending.source == RESULTS_GOAL:
                                late_return = session.pending, seq, restarts, late_tap
                            if reward_owned:
                                with suppress(Exception):
                                    reward_return = _reward_ack(session, menu_step, frame, seq, phone.sequence, restarts)
                                    if reward_return:
                                        screen_log.seal_reward(seq, restarts, menu_step.review_epoch, menu_step.reward_review)
                        runs.in_battle = learning.battle_seen = False
                        runs.returning = True
                        pending = watching = locked_hand = None
                    if (decision.choice == "tap" and not in_round and not runs.returning
                            and getattr(screen_log, "trace_selection", False) is True
                            and callable(getattr(session, "note_selection", None))):
                        session.note_selection(decision, frame, action, seq)
                    rejected_menu = None
                    entry_ack = ((session.pending, seq) if not in_round and decision.choice == "tap"
                                 and session.phase == "event_run" and seq == frame.seq + 1 else None)
                    if (entry_ack and departure is None and not runs.started and runs.limit == 1 and trace_selection
                            and getattr(args, "pool_guard", False) is True and getattr(screen_log, "round", None) == "1"):
                        with suppress(Exception):
                            if (phone.screen_log is screen_log is learning.screen_log and learning.identity is identity
                                    and menu_step.connection == restarts and menu_step.seq == frame.seq
                                    and type(phone.sequence) is int
                                    and phone.sequence == seq and not router.counts.get("agentInputs")):
                                sample = learning.departure_header(frame.image, action, session.pending, seq)
                                if sample is not None:
                                    departure = session.pending, seq, restarts, sample
                    observer = ScreenObserver(previous=observer.reviewed if not in_round else None, entry_ack=entry_ack)
                    navigation_actions += 1
                    unknown = dict(outcome_unknown=True) if session.neutral_return else {}
                    event(device=phone.name, navigation=decision.choice, sent=True, **unknown)
                menu_step = None
                window.reset(time.monotonic())
                if (session.neutral_return and session.phase == "results" and not alternate_next
                        and identity and identity.owns(frame.image)):
                    first_next = (seq, action["x"] // 2, action["y"] // 2)
                    session.neutral_epoch = -1
                gate.previous = gate.last_y = None
                continue
            if assist:
                eligible=(runs.steps and runs.home_verified and runs.started and runs.in_battle
                          and not victory and not runs.returning and not pending and not watching
                          and at>=sp_lock_until and count<args.limit)
                swipe=await assist.observe(
                    frame=frame,at=at,detail=reader.detail,skills=skills,window=window,gate=gate,
                    eligible=eligible,local=bool(board or page),deadline=deadline,phone=phone,locked_hand=locked_hand,
                    foreground=lambda device: require_foreground(device,screen_log),reconnects=restarts)
                if swipe:
                    if clear_probe:
                        observe_clear(at)
                        if caption_stats and runs.in_battle:
                            caption_stats.close()
                    first_board = None
                    seq,partial,slot,details=swipe
                    count+=1
                    last_progress=time.monotonic()
                    record_play(partial, slot, details.get('hand'))
                    window.reset(last_progress)
                    event(device=phone.name,sent=True,**details)
                    if count>=args.limit:
                        break
                    continue
            if not ready:
                continue
            if runs.steps and page and page[0]=='results' and not victory:
                if (runs.in_battle and runs.started == runs.finished+1
                        and confirmed > cards_at_departure and hasattr(type(route), 'reward_clear')
                        and await asyncio.to_thread(route.reward_clear, frame)):
                    victory = True
                    event(device=phone.name, victory=runs.started, evidence='rewards')
                    gate.unsent(board)
                    window.reset(time.monotonic())
                    continue
                fail('clear_unverified')
                break
            if runs.returned(page):
                if getattr(args,'snapshot',None):
                    args.snapshot(page[0],frame.image)
                event(device=phone.name,returned=page[0],results=runs.finished)
                if runs.finished>=runs.limit or finished():
                    event(device=phone.name,stopped=('run_limit' if runs.finished>=runs.limit else
                                                    'finish_round'),results=runs.finished)
                    break
            read_ms=round((time.monotonic()-tick)*1000,1)
            budget=(3.6 if ticks is not None and ticks>=4 else 1.25) if board else 2.6
            if board and runs.in_battle and ticks is not None and ticks>=4:
                last_progress=at
            situation=None
            if args.execute:
                probe_cue = (frame, board, number, restarts) if navigating and trace_selection and board else None
                check_stp=bool(runs.steps and page and page[0]==runs.steps[-2])
                funds=None
                if check_stp:
                    _,funds=await asyncio.gather(asyncio.to_thread(require_foreground,phone,screen_log),
                                                 asyncio.to_thread(route.balance,frame))
                else:
                    await asyncio.to_thread(require_foreground,phone,screen_log)
                checked=time.monotonic()
                if checked>=deadline or checked-at>budget or stop.is_set():
                    gate.unsent(board)
                    skipped+=1
                    event(device=phone.name,discarded='late_or_stopped',
                          elapsed_ms=round(1000*(checked-at)),ticks=ticks)
                    continue
                try:
                    number,video,new_at=await latest.get(number,timeout=.65)
                    if new_at<checked-.18:
                        number,video,new_at=await latest.get(number,timeout=.55)
                except (asyncio.TimeoutError,VideoLost):
                    gate.unsent(board)
                    skipped+=1
                    event(device=phone.name,discarded='missing_confirmation')
                    continue
                new,other,_,new_page=read(video,new_at,number)
                observed+=1
                while (board and other is None and new_page is None and
                       reader.detail.get('marker',0.) >= .58 and
                       time.monotonic()<min(checked+.43,at+1.1,deadline) and
                       not stop.is_set()):
                    try:
                        number,video,new_at=await latest.get(number,timeout=.15)
                    except (asyncio.TimeoutError,VideoLost):
                        break
                    new,other,_,new_page=read(video,new_at,number)
                    observed+=1
                evidence,prior_board,evidence_at=frame,board,at
                reacquire_until=min(deadline,at+budget,checked+.5)
                while (router and confirm_same(board,page,other,new_page)
                       and not window.stable(time.monotonic())):
                    remaining=reacquire_until-time.monotonic()
                    if remaining<=0 or stop.is_set():
                        break
                    try:
                        number,video,new_at=await latest.get(number,timeout=min(.45,remaining))
                    except (asyncio.TimeoutError,VideoLost):
                        break
                    evidence,prior_board,evidence_at=new,other,new_at
                    new,other,_,new_page=read(video,new_at,number)
                    observed+=1
                if (not confirm_same(board,page,other,new_page)
                        or router and not window.stable(time.monotonic())
                        or not runs.ready(new,new_page,new_at)):
                    gate.unsent(board)
                    skipped+=1
                    event(device=phone.name,discarded='screen_changed')
                    continue
                if check_stp:
                    if not funds or not route.balance_stable(frame,new):
                        unreadable+=1
                        if unreadable>=3:
                            fail('stp_unverified')
                            break
                        gate.unsent(board)
                        continue
                    unreadable=0
                    event(device=phone.name,stamina=int(funds[0]),capacity=int(funds[1]))
                    if funds[0]<route.quest.stp:
                        fail('stp_unavailable')
                        break
                    if not (route.cost_ok(page,frame,funds) and route.cost_ok(new_page,new,funds)):
                        fail('cost_changed')
                        break
                    game = getattr(screen_log, 'game', None)
                    if game is not None and not game.confirm(route.quest):
                        fail('cost_changed')
                        break
                if board and skills and runs.in_battle:
                    situation=skills.stable(evidence.image,prior_board,new.image,other)
                    last_read=skills.read(new.image,other)
                    slow=time.monotonic()-at>2.25
                    late_badge=(not situation.sp_ready or situation.skills!=last_read.skills)
                    if (slow or (late_badge and last_read.sp_ready
                                and (skills.ticks(new.image,other) or 0)>=4
                                and time.monotonic()+.20<min(at+budget,deadline))):
                        try:
                            n,v,fresh_at=await latest.get(number,timeout=.18)
                        except (asyncio.TimeoutError,VideoLost):
                            if slow:
                                gate.unsent(board)
                                skipped+=1
                                event(device=phone.name,discarded='missing_confirmation')
                                continue
                        else:
                            number=n
                            latest_frame,latest_board,_,_=read(v,fresh_at,n)
                            observed+=1
                            if not confirm_same(other,None,latest_board,None):
                                gate.unsent(board)
                                skipped+=1
                                event(device=phone.name,discarded='skill_frame_changed')
                                continue
                            situation=skills.stable(new.image,other,latest_frame.image,latest_board)
                            evidence,prior_board,evidence_at=new,other,new_at
                            new,other,new_at=latest_frame,latest_board,fresh_at
                frame,board,page=new,other,new_page
                last_frame=new_at
            info=(analyze(board,args.team,frame.width,frame.height,situation) if board else
                  dict(page=page[0],action=page[1]))
            remaining=skills.ticks(frame.image,board) if skills and board else None
            if deal_at is not None and low_timer(frame.image, board, remaining):
                gate.unsent(board)
                skipped += 1
                event(device=phone.name, discarded="late_or_stopped")
                continue
            if situation:
                info['time_bars']=remaining
            turn_at = gate.since if deal_at is None else deal_at
            def too_late(now):
                return (now-last_frame>.35 or now-at>budget or now>=deadline or stop.is_set() or
                        router and not window.stable(now) or
                        deal_at is not None and (window.epoch != deal_epoch or phone.sequence != seq or getattr(latest, "error", None)) or
                        board and not within_turn(now-at,now-turn_at,remaining))
            now=time.monotonic()
            late = too_late(now)
            if board and pending and not late:
                unverified('hand_changed', at)
                watching = None
                now = time.monotonic()
                late = too_late(now)
            if late:
                gate.unsent(board)
                skipped+=1
                event(device=phone.name,discarded='late_or_stopped')
                continue
            if args.execute:
                if finished():
                    event(device=phone.name,stopped='finish_round',results=runs.finished)
                    break
                if page and runs.steps and not route.open_for(page[0]):
                    fail('quest_closed')
                    break
                sp_end = None
                if (strategy.rules and situation and runs.started
                        and count+3<=args.limit and gate.since is not None and
                        remaining is not None and remaining>=5 and
                        now-gate.since<=1.95 and now+5<deadline):
                    from .sp_turn import Turn,apply_sp
                    kind=strategy.choose(board,situation,info)
                    trigger=kind and skills.trigger(frame.image,frame.width,frame.height)
                    if trigger:
                        turn=Turn(number,frame,board,info,last_frame)
                        end=min(deadline,gate.since+5.65)
                        ok=await apply_sp(turn,kind,trigger,phone=phone,latest=latest,
                                          skills=skills,reader=reader,event=event,end=end,stop=stop)
                        number,frame,board,info,last_frame=turn.number,turn.frame,turn.board,turn.info,turn.at
                        seq=frame.seq
                        count+=turn.taps
                        if turn.taps:
                            sp_end = end
                            window.reset(time.monotonic())
                            sp_lock_until=gate.since+10.
                            last_progress=time.monotonic()
                        if (not ok or time.monotonic()>=end or stop.is_set() or
                                time.monotonic()-last_frame>.35):
                            skipped+=1
                            if not turn.taps:
                                gate.unsent(board)
                                event(device=phone.name,discarded='late_or_stopped')
                                continue
                            event(device=phone.name,sp='hand_unconfirmed')
                            continue
                if page and getattr(args,'snapshot',None):
                    args.snapshot(page[0],frame.image)
                if first_board:
                    first_board.row.pop("first_sent", None)
                guarded = live_guarded(phone)
                live_hand = guarded and board is not None and sp_end is None

                def verify_action():
                    now = time.monotonic()
                    late = too_late(now) if sp_end is None else (
                        now >= sp_end or now - last_frame > .35 or stop.is_set())
                    if deal_at is not None and late:
                        raise _LiveHandExpired
                    if (late and live_hand and now < deadline and not stop.is_set()
                            and not (finish and finish.is_set()) and not getattr(latest, "error", None)):
                        ended = getattr(phone.live_guard, "ended", None)
                        if not (ended and ended.is_set()):
                            raise _LiveHandExpired
                    if late or finished():
                        raise RuntimeError("Live action expired before input")

                input_start = time.monotonic() if board and len(board.enabled) == 4 and sp_end is None else None
                try:
                    seq=await guarded_input(phone,info['action'],replace(frame, captured=last_frame) if live_hand else frame,
                                            before_input=verify_action if guarded or deal_at is not None else None)
                except _LiveHandExpired:
                    gate.unsent(board)
                    if first_board:
                        first_board.checked(True)
                    skipped+=1
                    if guarded:
                        nav_count("live_hand_expired")
                    event(device=phone.name,discarded='late_or_stopped')
                    continue
                if first_board:
                    first_board.acknowledged(board)
                    first_board = None
                if learning and page:
                    learning.acknowledge(page)
                penultimate_at = window.items[-2].at if probe_cue and len(window.items) >= 2 else None
                window.reset(time.monotonic())
            count+=1
            last_progress=time.monotonic()
            if args.execute and board:
                if assist:
                    assist.result(False)
                native = input_start is not None and frame.seq + 1 == seq
                renewed = native and deal_at is not None
                record_play(board, info['pick']['slot'], info.get('hand'), native=native, renewed=renewed)
                if renewed:
                    nav_count("deal_sent")
                if input_start is not None:
                    pending.measure_input(info, at, input_start, ticks, remaining)
                    if probe_cue is not None:
                        with suppress(Exception):
                            start_probes(*probe_cue)
                        probe_cue = None
                if info.get('absolute_armed'):
                    from .sp_turn import AbsoluteWatch
                    watching=AbsoluteWatch(info['pick']['slot'],last_progress)
            event(device=phone.name,sent=args.execute,read_ms=read_ms,
                  total_ms=round((last_progress-at)*1000),**info)
            runs.commit(page)
            if page and runs.returning:
                pending = watching = locked_hand = None
            if runs.steps and page and page[0]==runs.confirm:
                cards_at_departure=confirmed
                victory=False
            if count>=args.limit:break
    except Exception as exc:
        if not failure:
            failure = ('menu_unverified' if navigating and isinstance(exc, NavigationIncomplete)
                       else 'stream_error')
        raise
    finally:
        if menu_step:
            menu_step.discard()
        if outcome_task:
            outcome_task.cancel()
        if assist:
            await assist.close()
        if screen_log is not None:
            try:
                if failure is None and not stop.is_set() and not finished() and runs.finished < runs.limit:
                    if time.monotonic() >= deadline:
                        failure = 'timeout'
                    elif count >= args.limit:
                        failure = 'limit'
                if failure:
                    phase = _failure_phase(runs, failure, cue, victory)
                    await asyncio.to_thread(screen_log.failure, phase, failure)
            except Exception:
                pass
        event(device=phone.name,transport=getattr(type(phone),'transport','webrtc'),frames=observed,received=past_frames+latest.number,
              actions=count+navigation_actions,confirmed_cards=confirmed,completed=runs.finished,discarded=skipped,
              backlog_drops=past_drops+latest.dropped,reconnects=restarts,
              sent=bool(args.execute and (count or navigation_actions)))
    return runs.finished


async def run_live(phone, args, stop):
    stop=SessionGuard(stop,args.seconds+180)
    if hasattr(args, "live_source") and (args.launch or args.live_source is None):
        raise RuntimeError("Invalid or consumed live video source")
    if args.launch:
        await asyncio.sleep(6)
        cold=getattr(args,'network_check',False) or getattr(args,'manage',False)
        if cold and not stop.is_set():
            for delay in (0,5,10):
                await asyncio.sleep(delay)
                if stop.is_set():return 0
                check=await asyncio.to_thread(phone.call,'POST',phone.path+'/op',
                                              dict(op='ip_check',args={}))
                if check.get('data',{}).get('ok') is True:
                    break
            else:
                raise RuntimeError('Cloud phone network unavailable')
        if stop.is_set():return 0
        await asyncio.to_thread(phone.act,dict(op='open_app',package=PACKAGE))
        for _ in range(75 if cold else 9):
            if stop.is_set():return 0
            await asyncio.sleep(1)
    if stop.is_set():return 0
    initial=await asyncio.to_thread(phone.observe)
    if initial.package!=PACKAGE:
        raise RuntimeError('Start Dragon Poker before live view')
    if stop.is_set():return 0
    if hasattr(args, "live_source"):
        if args.identity.owns(initial.image) is not True:
            raise RuntimeError("Live video requires the registered character")
        source, args.live_source = args.live_source, None
        async with source as latest:
            return await process(phone, latest, initial, args, stop, reopen=None)
    async with AsyncExitStack() as stack:
        async def reopen():
            await stack.aclose()
            await asyncio.to_thread(require_foreground,phone)
            source,_=await stack.enter_async_context(connect(phone))
            return source
        latest,_=await stack.enter_async_context(connect(phone))
        return await process(phone,latest,initial,args,stop,reopen=reopen)
