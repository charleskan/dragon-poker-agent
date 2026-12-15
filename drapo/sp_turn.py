"""Bounded pre-card actions for the visually verified, all-CPU grassland route."""
from dataclasses import dataclass, replace
import time

from .device import Frame
from .runtime import analyze
from .stream import guarded_input, refresh_hand
from .vision import Board


@dataclass
class Turn:
    """Track the last acknowledged sequence even when no card may be sent."""
    number: int
    frame: Frame
    board: Board
    info: dict
    at: float
    taps: int = 0


@dataclass
class AbsoluteWatch:
    """Link a short-lived banner to the verified play. Never initiate input."""
    slot: int
    sent_at: float
    seen: bool = False
    played: bool = False

    def update(self,at,*,banner,played_slot=None):
        if at<self.sent_at or at-self.sent_at>8:
            return 'expired'
        self.seen |= banner
        self.played |= played_slot==self.slot
        if self.seen and self.played:
            return 'banner_seen'
        return None


async def apply_sp(turn,kind,trigger,*,phone,latest,skills,reader,event,end,stop):
    """Open, re-read, select, re-read. The caller sends at most one final swipe."""
    if kind not in ('absolute','shuffle3','wcombo'):
        raise ValueError('Unknown SP')
    from .strategies import double_fusion
    def ready(minimum):
        now=time.monotonic()
        return (not stop.is_set() and now<end and now-turn.at<.29
                and (skills.ticks(turn.frame.image,turn.board) or 0)>=minimum)

    async def tap(step,action):
        seq=await guarded_input(phone,action,turn.frame)
        turn.taps+=1
        turn.frame=replace(turn.frame,seq=seq)
        event(device=phone.name,sp=step,sent=True,action=action,hand=turn.info['hand'],
              field=turn.info['field'])

    async def refresh(**options):
        turn.number,obs=await refresh_hand(phone,latest,turn.number,turn.frame,
                                           turn.frame.seq,turn.board,reader,end,stop,**options)
        if not obs:
            return None
        first,turn.frame,turn.board,turn.at=obs
        return first

    if not ready(5):
        # No input yet. The caller can use its checked, still-current hand.
        return True
    await tap('open',trigger)
    # The beginner pointer sweeps across the third button for a few frames
    # as the menu opens. Wait for the target name AND cost to become visible.
    first=await refresh(accept=lambda frame,_: bool(skills.selection(frame.image,kind)))
    if not first or not ready(2):
        event(device=phone.name,sp='menu_unconfirmed')
        return False
    a,b=first.image,turn.frame.image
    before=skills.stable(a,turn.board,b,turn.board)
    menu=skills.selection(b,kind)
    slot=turn.info['pick']['slot']
    if (not menu or skills.selection(a,kind)!=menu or not before.cpu_only
            or kind=='absolute' and before.skills[slot-1]!='attack'
            or kind=='wcombo' and not double_fusion(turn.board,before,slot) or not ready(4)):
        event(device=phone.name,sp='menu_unconfirmed')
        # Swiping while the menu is open merely closes it. Do not repeat
        # the tap, close an unknown prompt or swipe through a menu.
        return False
    await tap(kind,menu)
    first=await refresh(redraw=kind=='shuffle3',
                        accept=lambda frame,_: not skills.menu_visible(frame.image))
    if not first or not ready(2):
        return False
    a,b=first.image,turn.frame.image
    state=skills.stable(a,turn.board,b,turn.board)
    if not state.cpu_only:
        return False
    if kind=='shuffle3':
        state=replace(state,sp_used=True,sp_ready=False)
        turn.info=analyze(turn.board,turn.info['team'],turn.frame.width,turn.frame.height,state)
        event(device=phone.name,sp='redrawn',hand=turn.info['hand'])
    elif kind=='wcombo':
        if not (skills.double_armed(a) and skills.double_armed(b)
                and double_fusion(turn.board,state,slot)):
            event(device=phone.name,sp='selection_unconfirmed')
            return False
        turn.info['wcombo_armed']=True
        event(device=phone.name,sp='wcombo_armed')
    else:
        checked=skills.armed(a) and skills.armed(b)
        turn.info['absolute_armed']=checked
        event(device=phone.name,sp='armed' if checked else 'selection_unconfirmed')
    # Re-anchor the swipe to the current drag marker, even on a retained hand.
    turn.info['time_bars']=skills.ticks(b,turn.board)
    turn.info['action']=turn.board.swipe(turn.info['pick']['slot'],turn.frame.width,turn.frame.height)
    return ready(2)
