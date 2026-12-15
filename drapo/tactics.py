"""PvE choices from observed facts. All weights are heuristics, never game damage."""
from dataclasses import asdict, dataclass
from math import comb
from .policy import RANKS, decide, value


@dataclass(frozen=True)
class Situation:
    """Slot facts are turn-local. Unknown is different from a card without a skill."""
    skills: tuple = ('unknown',)*4
    protected: tuple = ()     # confirmed important ranks on the field
    low_hp: bool | None = None
    fusion_target: bool = False
    cpu_only: bool = False
    sp_ready: bool = False
    sp_used: bool = False
    sp_points: int | None = None
    fusion_targets: tuple = ()    # positively matched, compatible field cards

    def __post_init__(self):
        if len(self.skills)!=4 or any(s not in
                ('unknown','none','attack','heal','fusion') for s in self.skills):
            raise ValueError('Need four valid skill observations')
        if any(type(v) is not bool for v in (
                self.fusion_target,self.cpu_only,self.sp_ready,self.sp_used)):
            raise ValueError('Invalid battle flags')
        if self.low_hp is not None and type(self.low_hp) is not bool:
            raise ValueError('Invalid HP evidence')
        if self.sp_points is not None and (type(self.sp_points)!=int or not 0<=self.sp_points<=100):
            raise ValueError('Invalid SP meter')
        if any(type(rank)!=int or rank not in RANKS for rank in self.fusion_targets):
            raise ValueError('Invalid fusion evidence')

    def payload(self):
        return asdict(self)


def choose(board, teammate, state):
    """Keep a formed run, then prefer useful skills that can participate in it."""
    field,hand=board.field,board.hand
    if any(type(rank)!=int or rank not in field for rank in state.protected):
        raise ValueError('Protected rank must be visible')
    base=decide(field,hand,'cpu' if state.cpu_only else teammate)
    choices=[x for x in base if x['slot'] in board.enabled]
    if not choices:
        raise ValueError('No playable card')
    if len(board.enabled)!=4:
        return choices[0],'guided',False
    current,_,already=value(tuple(sorted(field))) if field else ('none',0,())
    protected=set(state.protected)
    # If the team needs healing, leave the three-card run intact when possible.
    preserve=(current=='mini' and not state.cpu_only and teammate!='cpu'
              and (state.low_hp is True or bool(protected)))
    ranked=[]
    for option in choices:
        i=option['slot']-1
        rank=hand[i]
        role,_,active=value(tuple(sorted(field+(rank,))))
        involved=option['participation']
        skill=state.skills[i]
        bonus={'attack':.78,'heal':1.2 if state.low_hp else 0.,
               'fusion':.75 if state.fusion_target else 0.}.get(skill,0.)
        # A duplicate in a run is ambiguous. Never spend SP on that assumption.
        ambiguous=role in ('mini','straight') and rank in field
        straight=role=='straight'
        keep=len(protected.intersection(active))
        retains=preserve and set(already).issubset(active)
        score=option['score']+bonus*involved
        key=(keep,straight,retains,score,-i)
        # On an all-CPU lead an attack can be worth the risk: later CPUs
        # tend to fill a run. A mixed team needs stronger participation evidence.
        lead=state.cpu_only and not field and involved>=.50
        # An adjacent second card is worth protecting on a full CPU turn.
        # Three CPUs still get to complete the run. Never infer a pair of
        # lone, disconnected numbers is already a scoring hand.
        link=(state.cpu_only and len(field)==1 and involved>=.75
              and option['straight']>=.59 and abs(field[0]-rank) in (1,12))
        viable=lead or link or (involved>=.82 and rank in active)
        force=bool(bonus and viable and not ambiguous and state.sp_ready and
                   not state.sp_used and protected.issubset(active))
        ranked.append((key,option,force,bonus))
    _,best,force,bonus=max(ranked,key=lambda x:x[0])
    if best==choices[0]:
        reason='rank'
    elif protected and max(t[0][0] for t in ranked)>ranked[0][0][0]:
        reason='protect_skill'
    elif preserve and not ranked[0][0][2]:
        reason='keep_mini'
    elif bonus:
        reason='skill'
    else:
        reason='complete_run'
    return best,reason,force


def shuffle_targets(board, situation):
    """Find missing straight ranks that would retain every protected ally.

    A three-card redraw is only worth considering late in the turn order.
    Stop when a known scoring option already works. Never redraw a masked
    hand, a formed straight, or after using another SP.
    """
    field=board.field
    if (not situation.sp_ready or situation.sp_used or len(board.enabled)!=4
            or len(field) not in (3,4)):
        return ()
    current=value(tuple(sorted(field)))[0]
    if current in ('straight','four','three','three_seven','two_pair'):
        return ()
    wins=[]
    for rank in RANKS:
        role,_,involved=value(tuple(sorted(field+(rank,))))
        if role=='straight' and set(situation.protected).issubset(involved):
            if rank in board.hand:
                return ()
            wins.append(rank)
    if not wins:
        return ()
    # A useful alternative is available if our card joins the existing
    # scoring role together with an important ally.
    for rank in board.hand:
        role,_,involved=value(tuple(sorted(field+(rank,))))
        if role in ('full_house','four','five','lucky_seven'):
            return ()
        if situation.protected and rank in involved and set(situation.protected)<=involved:
            return ()
    return tuple(wins)


def redraw_estimate(targets):
    """Uniform redraw from the nine unseen ranks, a model assumption only."""
    return 1.-comb(9-len(targets),3)/comb(9,3)


def sp_plan(board, state, prefer_absolute, *, allow_shuffle=False):
    """Return at most one actionable SP. A preview has weaker requirements."""
    if (not state or not state.cpu_only or state.sp_used or not state.sp_ready
            or board.enabled!=(1,2,3,4)):
        return None
    if prefer_absolute:
        return 'absolute'
    if allow_shuffle and shuffle_targets(board,state):
        return 'shuffle3'
    return None
