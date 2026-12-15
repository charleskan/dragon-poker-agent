import json
import math
from pathlib import Path
import time

import cv2 as cv

from .device import Clousd, PACKAGE
from .policy import LABELS, decide
from .vision import Reader
from .route import Route

RETRY_PAGES=('startup_retry','startup_timeout')
LOGIN_NOTICES=('collab_bonus','clear_notice','daily_bonus')


def event(**msg):
    print(json.dumps(msg, ensure_ascii=False, separators=(',', ':')), flush=True)


class Gate:
    """One action per cue. A missing card during a drag does not reset the gate."""
    def __init__(self):
        self.locked = False
        self.blank = 0
        self.previous = None
        self.last_y = None
        self.last_page = None
        self.prior_page = None
        self.retry_at = None
        self.since = None
        self.dealt = False

    def update(self, board, marker, now, page=None, *, full_timer=False):
        if marker < .58:
            self.blank += 1
            if self.blank >= 2:
                self.locked = False
                self.since = None
                self.dealt = False
        else:
            self.blank = 0
            if self.since is None:
                self.since = now
        if board:
            # On a lead the game can show Drag several seconds before the
            # cards finish sliding in. Only re-anchor once, on the first
            # readable hand with positive full-timer evidence.
            if not self.dealt and full_timer and not self.locked:
                self.since=now
            self.dealt=True
            key = ('cards', board.field, board.hand, board.enabled)
        elif page and marker < .58:
            key = ('page', page[0], page[1]['x'], page[1]['y'])
        else:
            key = None
        stable = key is not None and key == self.previous
        if board:
            stable = stable and self.last_y is not None and abs(board.y - self.last_y) <= 8
        self.last_y = board.y if board else None
        self.previous = key
        if not stable:
            return False
        if board:
            if self.locked or now - self.since > 2.6:
                return False
            self.locked = True
            self.last_page = None
        else:
            if page[0] in RETRY_PAGES:
                if self.retry_at is not None and now-self.retry_at<12:
                    return False
                self.retry_at=now
            elif page[0] == self.last_page:
                return False
            self.prior_page = self.last_page
            self.last_page = page[0]
        return True

    def unsent(self, board):
        """Cancel a proposal before input. Never call after dispatch, even on timeout."""
        if board:
            self.locked=False
        else:
            self.last_page=self.prior_page
        self.previous=None


class Runs:
    """Require the right home screen on launch, then count confirmed returns."""
    def __init__(self, limit, *, require_home=False, steps=()):
        # A selected quest must be entered from its own menu in order. Only a
        # confirmed return after a result may resume later in that path.
        self.steps=tuple(steps)
        if self.steps and (len(self.steps)<3 or len(set(self.steps))!=len(self.steps)):
            raise ValueError('Invalid quest path')
        self.next_step=0
        self.home=self.steps[0] if self.steps else 'dungeon'
        self.confirm=self.steps[-1] if self.steps else 'grassland'
        self.menus=self.steps[:-1] if self.steps else ('everyone','area','stage','dungeon')
        self.limit=limit
        self.started=0
        self.finished=0
        self.in_battle=False
        self.returning=False
        self.startup_retries=0
        self.error_since=None
        self.entered_menu=False
        self.home_verified=not require_home
        self.still=None
        self.since=None

    def retry_state(self, page, now):
        if not page or page[0] not in RETRY_PAGES or self.entered_menu or self.in_battle:
            self.error_since=None
            return None
        if self.error_since is None:
            self.error_since=now
        elapsed=now-self.error_since
        if self.startup_retries>=2:
            return 'exhausted' if elapsed>=6 else 'wait'
        return 'wait' if elapsed<(22,45)[self.startup_retries] else 'ready'

    def ready(self, frame, page, now):
        """Result cards animate on top of an already-visible Next button."""
        if not page or page[0]!='results':
            self.still=self.since=None
            return True
        region=cv.resize(frame.image,(90,200),interpolation=cv.INTER_AREA)[21:122]
        if self.still is None or cv.absdiff(region,self.still).mean()>1.6:
            self.still=region
            self.since=now
        return now-self.since>=2.25

    def allowed(self, page):
        if page is None:
            return True
        if page[0] in LOGIN_NOTICES:
            return bool(self.steps) and not self.entered_menu and not self.in_battle
        if not self.home_verified and page[0] not in ('start',self.home,*RETRY_PAGES):
            return False
        if self.returning:
            return page[0] in (*self.menus,'teammates')
        if self.in_battle:
            return page[0] in ('results','level_energy')
        if page[0] in RETRY_PAGES:
            return not self.entered_menu and self.startup_retries<2
        if page[0]=='start':
            return not self.entered_menu
        if self.steps:
            return self.started<self.limit and page[0]==self.steps[self.next_step]
        return page[0]!=self.confirm or self.started<self.limit

    def returned(self, page):
        if self.returning and page and page[0]!='teammates' and self.allowed(page):
            self.returning=False
            self.finished+=1
            if self.steps:
                self.next_step=self.steps.index(page[0])
            return True
        return False

    def commit(self, page):
        if page and page[0] in LOGIN_NOTICES:
            return
        if page and page[0]==self.home:
            self.home_verified=True
        if self.steps and page and page[0] in self.menus:
            self.next_step=self.steps.index(page[0])+1
        if page and page[0]!='start' and page[0] not in RETRY_PAGES:
            self.entered_menu=True
        if page is None:
            self.in_battle=True
        elif page[0] in RETRY_PAGES:
            self.startup_retries+=1
            self.error_since=None
        elif page[0]==self.confirm:
            self.started+=1
            self.in_battle=True
        elif page[0] in ('results','teammates'):
            self.in_battle=False
            self.returning=True


def analyze(board, team, w, h, situation=None):
    extra={}
    if situation is None:
        pick=next(c for c in decide(board.field,board.hand,team) if c['slot'] in board.enabled)
    else:
        from .tactics import choose
        pick,why,force=choose(board,team,situation)
        extra.update(situation=situation.payload(),reason=why,prefer_absolute=force,team=team)
    return dict(hand=[LABELS[x] for x in board.hand], field=[LABELS[x] for x in board.field],
                confidence=board.confidence, enabled=board.enabled, pick=pick,
                action=board.swipe(pick['slot'], w, h),**extra)


def run(device, args, stop, clock=time.monotonic):
    reader = Reader()
    route, gate = Route(args.route), Gate()
    runs=Runs(getattr(args,'runs',1))
    end = clock() + args.seconds
    last_progress = clock()
    if args.launch:
        device.act(dict(op='open_app', package=PACKAGE))
    count, observed, stale = 0, 0, 0
    started = False
    try:
        while clock() < end and not stop.is_set():
            begin = clock()
            frame = device.observe()
            observed += 1
            if frame.package != PACKAGE:
                if not started and args.launch and clock() - last_progress < 15:
                    stop.wait(1)
                    continue
                raise RuntimeError('Dragon Poker not in foreground')
            started = True
            if min(frame.width, frame.height) < 240 or abs(
                    frame.height/frame.width - frame.image.shape[0]/frame.image.shape[1]) > .03:
                raise ValueError('Invalid screen geometry')
            board = reader.read(frame.image)
            marker = reader.detail.get('marker', 0.)
            page = route.match(frame) if not board and marker < .58 else None
            if not runs.allowed(page) or not runs.ready(frame,page,begin):
                page=None
            if gate.update(board, marker, begin, page):
                if runs.returned(page):
                    event(device=device.name,returned=page[0],results=runs.finished)
                    if runs.finished>=runs.limit:
                        break
                if board:
                    info = analyze(board, args.team, frame.width, frame.height)
                else:
                    info = dict(page=page[0], action=page[1])
                age = clock() - begin
                if age > 1.25 or clock() >= end or stop.is_set():
                    gate.unsent(board)
                    stale += 1
                    event(device=device.name, discarded='late_or_stopped', elapsed_ms=round(age*1000))
                else:
                    if args.execute:
                        if isinstance(device, Clousd):
                            device.act(info['action'], frame=frame)
                        else:
                            device.act(info['action'])
                    count += 1
                    last_progress = clock()
                    event(device=device.name, sent=args.execute, read_ms=round(age*1000),
                          total_ms=round((clock()-begin)*1000), **info)
                    runs.commit(page)
                    if count >= args.limit:
                        break
            elif clock() - last_progress >= args.idle:
                event(device=device.name, stopped='no_recognized_action')
                break
            stop.wait(max(.0, .18 - (clock() - begin)))
    finally:
        event(device=device.name, frames=observed, actions=count, late=stale,
              sent=bool(args.execute and count))


def replay(file, team, *, skills=False):
    """For images report one decision. For movies sample timestamped frames at ~5 fps."""
    reader, gate = Reader(), Gate()
    if skills:
        from .skills import SkillReader
        from .tactics import shuffle_targets
        skill_reader=SkillReader()

    def preview(frame,board):
        h,w=frame.shape[:2]
        if not skills or abs(h/w-20/9)>.002:
            return analyze(board,team,w,h)
        image=cv.resize(frame,(540,1200),interpolation=cv.INTER_AREA)
        state=skill_reader.read(image,board)
        targets=shuffle_targets(board,state)
        return dict(**analyze(board,team,w,h,state),time_bars=skill_reader.ticks(image,board),
                    redraw_targets=[LABELS[i] for i in targets],single_frame_preview=True)
    if Path(file).suffix.lower() in ('.png','.jpg','.jpeg','.webp','.bmp'):
        frame = cv.imread(str(file))
        if frame is None:
            raise ValueError('Cannot open image')
        board = reader.read(frame)
        if board:
            event(sent=False, **preview(frame,board))
        else:
            event(sent=False, result='skip', diagnostic=reader.detail)
        return
    capture = cv.VideoCapture(str(file))
    fps = capture.get(cv.CAP_PROP_FPS)
    if not capture.isOpened() or not math.isfinite(fps) or fps <= 0:
        raise ValueError('Cannot open recording')
    step = max(1, round(fps / 5))
    index = choices = 0
    try:
        while capture.grab():
            index += 1
            if (index - 1) % step:
                continue
            ok, frame = capture.retrieve()
            if not ok:
                raise ValueError('Video decode failed')
            board = reader.read(frame)
            t = (index-1)/fps
            if gate.update(board, reader.detail.get('marker',0), t):
                choices += 1
                event(t=round(t,2), sent=False, **preview(frame,board))
    finally:
        capture.release()
    event(frames=index, decisions=choices, sent=False)
