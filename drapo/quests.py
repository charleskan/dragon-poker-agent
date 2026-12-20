"""Local JP quest catalogue. Clients select keys, never taps or paths."""
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import cv2 as cv
import numpy as np

from .device import Frame, PACKAGE
from .route import Route, labels
from .stamina import recognize, strip

ROOT=Path('private/quests')
NORMAL=('dungeon','everyone','area','stage','depart')
SPECIAL=('special','event_list','collab','difficulty','depart')
CORE=('start','startup_retry','startup_timeout','results','level_energy','teammates')
EXPIRES=datetime(2026,12,25,2,59,tzinfo=timezone.utc)
ROLE=(47,32,55,23)
OK=(355,636,108,50)


@dataclass(frozen=True)
class Quest:
    key: str
    title: str
    jp: str
    row: int
    stp: int | None = 9
    difficulty: str = '★ 1'
    until: datetime | None = None
    unlock: int | None = None
    folder: Path | None = None
    scanned: bool = False
    vmos_event: bool = False  # The game determines current availability at departure.

    @property
    def event(self):
        return self.vmos_event or self.until is not None

    def expired(self, now=None):
        return not self.vmos_event and self.until is not None and (now or datetime.now(timezone.utc))>=self.until

    @property
    def steps(self):
        return SPECIAL if self.event else NORMAL


def festival(key,level,row,cost,unlock=None):
    return Quest(key,'亂馬 ½','必殺シャンプー',row,cost,level,EXPIRES,unlock)


CATALOGUE={q.key:q for q in (
    Quest('grass','初始草原','冒険をはじマローン！',0),
    Quest('red','紅色暴走者','赤色の暴れん坊',1),
    Quest('blue','藍色暴走者','青色の暴れん坊',2),
    Quest('green','綠色暴走者','緑色の暴れん坊',3),
    festival('ranma-easy','初級',0,24),
    festival('ranma-hard','上級',1,60),
    festival('ranma-oni','鬼級',2,0,3),
    festival('ranma-dragon','竜級',3,0,5),
    festival('ranma-god','神級',4,0,10),
    festival('ranma-king','竜王級',5,0,12),
)}


class QuestRoute(Route):
    moving_rows=frozenset({'event_list'})
    identity=None

    def match(self,frame):
        page=super().match(frame)
        if page and self.identity and page[0] in (*self.steps,'daily_bonus','clear_notice','collab_bonus'):
            if not self.identity.owns(frame.image):
                return None
        if not page and self.quest.scanned and self.identity and self.identity.owns(frame.image):
            from .discovery import check_departure
            return check_departure(self,frame)
        return page

    def __init__(self, base, quest):
        self.quest=quest
        self.steps=quest.steps
        shared=CORE if quest.event else (*CORE,'dungeon','everyone','area')
        self.pages={name:base.pages[name] for name in shared}
        self.anchors={name:base.anchors[name] for name in shared}
        self.samples={}
        with np.load(ROOT/'outcomes.npz',allow_pickle=False) as f:
            self.outcomes={name:f[name] for name in ('clear','over','hint','close')}

    def outcome(self,frame):
        image=frame.image
        if image.shape[:2]!=(1200,540):
            image=cv.resize(image,(540,1200),interpolation=cv.INTER_AREA)
        gray=cv.cvtColor(image,cv.COLOR_BGR2GRAY)
        def seen(name,x,y):
            sample=self.outcomes[name]
            h,w=sample.shape
            scores=cv.matchTemplate(gray[y-8:y+h+8,x-12:x+w+12],sample,cv.TM_CCOEFF_NORMED)
            return cv.minMaxLoc(scores)[1]>.91
        if seen('over',62,418) or (seen('hint',190,495) and seen('close',214,636)):
            return 'defeat'
        if seen('clear',61,405):
            return 'clear'
        return None

    def register(self, key, source, *boxes):
        self.sample(key,ROOT/(source+'.png'),*boxes)

    def sample(self, key, path, *boxes):
        image=read(path)
        self.pages[key],self.anchors[key]=labels(image,boxes)
        self.samples[key]=path

    def open_for(self, name):
        return name not in self.steps or not self.quest.expired()

    def balance(self,frame):
        return recognize(frame.image)

    def balance_stable(self,first,second):
        a,b=strip(first.image),strip(second.image)
        return cv.absdiff(a,b).mean()<12

    def cost_ok(self, page, frame, balance=None):
        if page[0]!=self.steps[-2]:
            return True
        image=cv.resize(frame.image,(540,1200),interpolation=cv.INTER_AREA)
        y=round(page[1]['y']*1200/frame.height)+40
        x=355 if self.quest.event else 367
        area=image[y-3:y+22,x-4:385]
        if area.shape[0]!=25:
            return False
        # Compare the shape of the exact price, not just the text "STP".
        # A red price may persist after an over-cap level-up. Only allow it
        # with evidence of sufficient current STP, never from colour alone.
        if balance is not None and balance[0]<self.quest.stp:
            return False
        scores=cv.matchTemplate(area[:,:,2],self.digits,cv.TM_CCOEFF_NORMED)
        _,best,_,(left,top)=cv.minMaxLoc(scores)
        patch=area[top:top+19,left:left+self.digits.shape[1]]
        if best<.90:
            return False
        b,g,r=cv.split(patch)
        red=((r>165)&(g<95)&(b<95)).sum()
        if red>=30:
            return balance is not None
        return (all(cv.matchTemplate(c,self.digits,cv.TM_CCOEFF_NORMED)[0,0]>.88
                    for c in (b,g)) and ((r>170)&(g>170)&(b>170)).sum()>=30 and red<12)


def read(path):
    if not path.is_file():
        raise ValueError('Missing menu sample')
    im=cv.imread(str(path))
    if im is None or im.shape[:2]!=(1200,540):
        raise ValueError('Wrong profile geometry')
    return im


def select_route(base,key,*,preview=False,entry=None):
    q=entry or CATALOGUE[key]
    if q.unlock or (not preview and q.expired()):
        raise ValueError('Quest locked or closed')
    route=QuestRoute(base,q)
    add=route.register
    add('start','login/title',(272,654,188,24),(86,563,327,84),(168,1152,250,16))
    add('collab_bonus','login/bonus',ROLE,(473,335,41,40),(108,383,289,89),(113,675,267,66))
    add('clear_notice','login/notice',ROLE,(224,639,98,46),(156,548,235,24),(149,596,240,22))
    # The day counter, rewards and stamped squares change at rollover.
    # Require the enrolled name, the Tap Screen cue and both daily headings.
    route.sample('daily_bonus',ROOT/'login/daily.jpg',ROLE,(305,706,184,31),
                 (44,131,449,47),(160,206,143,31))
    dy=q.row*115
    if q.event:
        add('special','home',ROLE,(204,918,132,47),(28,919,110,42),(388,921,121,42))
    if q.scanned:
        from .registration import apply
        apply(route)
    elif q.folder:
        from .registration import apply
        apply(route)
    elif q.event:
        add('event_list','event/list',ROLE,(186,631,151,68),(149,703,235,22),(132,765,280,23))
        add('collab','event/info',ROLE,(90,457,358,55),(141,196,255,24),(131,222,286,27))
        add('difficulty','event/levels',(277,191,152,26),(274,264+dy,115,22),
            (387,264+dy,53,22),(382,312+dy,95,24))
        add('depart','event/'+('beginner','higher')[q.row],(180,148,110,25),OK,
            (296,148,53,24),(153,219,303,23))
    else:
        add('stage','normal/stages',(274,193,99,20),(273,264+dy,154 if not dy else 117,22),
            (273,264+dy,33,22),(334,312+dy,143,24))
        if q.key=='grass':
            route.pages['depart']=base.pages['grassland']
            route.anchors['depart']=base.anchors['grassland']
            route.samples['depart']=Path('private/samples/quest-start.png')
        else:
            add('depart','normal/'+q.key,(211,147,119,25),OK,(212,147,32,25),(212,189,114,24))
        route.samples.update(dungeon=ROOT/'home.png',everyone=ROOT/'normal/party.png',
                             area=ROOT/'normal/areas.png')
    for name,path in route.samples.items():
        image=read(path)
        if name==q.steps[-2]:
            left=355 if q.event else 367
            route.digits=image[315+dy:334+dy,left:381,2].copy()
        found=route.match(Frame(image,PACKAGE,1080,2400))
        if not found or found[0]!=name:
            raise ValueError('Calibration mismatch on '+name)
    return route


def preview_steps(route):
    """Replay actual private menu samples in order, stopping before battle."""
    from .runtime import Runs
    runs=Runs(1,require_home=True,steps=route.steps)
    for name in ('start',*route.steps):
        if route.quest.scanned and name=='depart':
            # Scanning never opens a difficulty or the actual departure dialog.
            # The missing final step must be checked live, not fabricated here.
            if runs.started:
                raise ValueError('Unexpected early battle')
            return
        frame=Frame(read(route.samples[name]),PACKAGE,1080,2400)
        page=route.match(frame)
        if not page or page[0]!=name or not runs.allowed(page):
            raise ValueError('Menu replay failed')
        cost_ok=route.cost_ok(page,frame)
        runs.commit(page)
        yield name,cost_ok
    if not runs.in_battle or runs.started!=1:
        raise ValueError('Unverified path')
