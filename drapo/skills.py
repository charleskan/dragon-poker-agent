"""Conservative recognition of the skill badges and CPU marks in a playable hand."""
from pathlib import Path
import cv2 as cv
import numpy as np
from .tactics import Situation
from .vision import FIELD_X

MODEL=Path(__file__).resolve().parents[1]/'model'/'skills.npz'
SLOTS=(117,245,372,500)
SEATS=(85,193,409,517)
FUSION=Path(__file__).resolve().parents[1]/'private'/'web-reference'/'fusion.npz'


def fusion_templates(path=None):
    path=path or FUSION
    if not path.is_file() or path.is_symlink() or path.stat().st_size>300000:
        return None
    try:
        with np.load(path,allow_pickle=False) as profile:
            parts={k:profile[k] for k in ('wcombo','armed','fusion','target','price','meter')}
            if any(t.dtype!=np.uint8 or t.ndim!=2 or min(t.shape)<6 or max(t.shape)>148 or
                   t.std()<23 for t in parts.values()):
                return None
            offset=profile['target_offset']
            if offset.shape!=(2,) or offset.dtype.kind!='i' or not np.all(np.abs(offset)<=90):
                return None
            return {**parts,'target_offset':tuple(map(int,offset))}
    except (ValueError,KeyError,OSError,EOFError):
        return None


def similarity(gray, template, x, y, radius=4):
    h,w=template.shape
    x0,y0=max(x-w//2-radius,0),max(y-h//2-radius,0)
    band=gray[y0:y+h//2+radius+1,x0:x+w//2+radius+1]
    if band.shape[0]<h or band.shape[1]<w:
        return 0.
    scores=cv.matchTemplate(band,template,cv.TM_CCOEFF_NORMED)
    _,score,_,(left,top)=cv.minMaxLoc(scores)
    detected=band[top:top+h,left:left+w]
    if cv.absdiff(detected,template).mean()>28:
        return 0.
    return score


class SkillReader:
    def __init__(self, path=MODEL):
        with np.load(path,allow_pickle=False) as model:
            self.badges=[model[k] for k in ('fire','thrust','forest','claw')]
            self.full=model['full']
            self.timer=model['timer']
            self.cpu=model['cpu']
            self.sp=model['sp']
            self.labels=[self.sp]+[model[k] for k in ('sp_small','sp_mid','sp_big','sp_lead','sp_pulse')]
            self.selected=model['selected']
            self.banner=model['banner']
            self.menu={k:model[k] for k in ('card_up','fifty','absolute','shuffle3')}
            self.cost=model['cost']
        self.equipped=tuple(self.menu)
        self.fusion=fusion_templates()
        if self.fusion:
            self.menu['wcombo']=self.fusion['wcombo']

    def set_equipped(self,items):
        # Only four menu positions have been visually calibrated. A second
        # independent name is required before the menu may be used.
        self.equipped=tuple(items[:4])
        known=[k for k in self.equipped if k in self.menu]
        if len(set(known))!=len(known) or len(known)<2:
            self.equipped=()

    def slot_skill(self, gray, x, y):
        attack=any(similarity(gray,t,x,y,radius=8)>=.88 for t in self.badges)
        fusion=self.fusion and similarity(gray,self.fusion['fusion'],x,y,radius=8)>=.94
        if attack and fusion:return 'unknown'
        return 'attack' if attack else 'fusion' if fusion else 'unknown'

    def targets(self,gray,board,y):
        if not self.fusion:return ()
        dx,dy=self.fusion['target_offset']
        indexes=((),(3,),(2,4),(1,3,5),(0,2,4,6))[len(board.field)]
        return tuple(rank for i,rank in zip(indexes,board.field)
                     if similarity(gray,self.fusion['target'],round(FIELD_X[i]*540/640)+dx,
                                   y-round(169*540/640)+dy)>=.94)

    def menu_visible(self,image):
        if image.shape!=(1200,540,3):return False
        gray=cv.cvtColor(image,cv.COLOR_BGR2GRAY)
        return any(similarity(gray,t,466,y)>=.84 for y in (96,157,218,278)
                   for t in self.menu.values())

    def selection(self,image,kind):
        """Recognize the enrolled SP loadout and an enabled target by name.

        Never select the other two skills. Ignore the changing numeric price,
        so the SP discount may end without changing the choice.
        """
        if (image.shape!=(1200,540,3) or kind not in ('absolute','shuffle3','wcombo')
                or kind not in self.menu):
            return None
        gray=cv.cvtColor(image,cv.COLOR_BGR2GRAY)
        if similarity(gray,self.full,511,63)<.92 or kind not in self.equipped:
            return None
        centres=(96,157,218,278)
        others=[(yy,key) for yy,key in zip(centres,self.equipped) if key in self.menu and key!=kind]
        witnesses=[item for item in others if item[1] in ('card_up','fifty')] or others
        if not witnesses or any(similarity(gray,self.menu[key],466,yy)<.92 for yy,key in witnesses):
            return None
        y=centres[self.equipped.index(kind)]
        price=self.fusion['price'] if kind=='wcombo' else self.cost
        if ([yy for yy in centres if similarity(gray,self.menu[kind],466,yy)>=.92]!=[y] or
                similarity(gray,price,435,y+19)<(.94 if kind=='wcombo' else .86)):
            return None
        panel=image[y-13:y+29,402:531].astype('int16')
        enabled=(panel[:,:,2]-panel[:,:,0]>60)&(panel[:,:,2]-panel[:,:,1]>55)
        if enabled.mean()<.19:return None
        return dict(op='tap',x=932,y=(y+6)*2)

    def armed(self,image):
        """The header changes to the pink スキル絶対発動 button before the swipe."""
        if image.shape!=(1200,540,3):return False
        label=image[42:56,400:411].astype('int16')
        if (label[:,:,2]-label[:,:,1]>70).mean()<.35:return False
        return similarity(cv.cvtColor(image,cv.COLOR_BGR2GRAY),self.selected,467,46)>=.94

    def double_armed(self,image):
        if not self.fusion or image.shape!=(1200,540,3):return False
        return similarity(cv.cvtColor(image,cv.COLOR_BGR2GRAY),self.fusion['armed'],467,46)>=.95

    def cast_banner(self,image):
        """Require both the diagonal SP caption and a drop from a full meter.

        The generic SUCCESS text also occurs on turns without an SP.
        The actual card skill may still miss the scoring role.
        """
        if image.shape!=(1200,540,3):return False
        meter=image[60:66,412:477]
        gold=(meter[:,:,2]>185)&(meter[:,:,1]>135)&(meter[:,:,0]<115)
        if gold[:,:39].mean()<.82 or gold[:,-6:].mean()>.20:return False
        white=cv.inRange(image[402:578,143:455],(143,143,143),(255,255,255))
        return similarity(white,self.banner,155,88,8)>=.90

    def trigger(self,image,width,height):
        """Locate the enabled SP label itself. A full bar alone is insufficient."""
        if image.shape!=(1200,540,3) or (width,height)!=(1080,2400):
            return None
        gray=cv.cvtColor(image,cv.COLOR_BGR2GRAY)
        # A tutorial pointer can obscure the bar without covering the digits.
        # The same label becomes gray outside a playable turn.
        # Color beside the letters stays red even when the text pulses.
        label=image[41:55,398:410].astype('int16')
        active=(label[:,:,2]-label[:,:,0]>70)&(label[:,:,2]-label[:,:,1]>65)
        if active.mean()<.33:return None
        meter=image[60:66,414:476]
        charged=(meter[:,:,2]>185)&(meter[:,:,1]>135)&(meter[:,:,0]<115)
        if not (charged.mean(axis=0)>.6).all() and similarity(gray,self.full,511,63)<.92:
            return None
        for label in self.labels:
            if similarity(gray,label,468,46)>=.90:
                # The text pulses within a fixed button. Every matching
                # rectangle contains the same central point.
                return dict(op='tap',x=936,y=92)
        return None

    def ticks(self,image,board):
        """Estimated green segments on the time bar. None means unknown."""
        if image.shape!=(1200,540,3) or len(board.enabled)!=4:return None
        y=round(board.y*540/640)
        if abs(y-834)>6:return None
        gray=cv.cvtColor(image,cv.COLOR_BGR2GRAY)
        if similarity(gray,self.timer,237,y-107)<.83:return None
        t=image[y-112:y-98,257:308].astype('int16')
        green=(t[:,:,1]-t[:,:,0]>70)&(t[:,:,1]>123)
        # Reject scattered green areas on a different background.
        cols=green.sum(axis=0)>=6
        if cols.any() and np.flatnonzero(cols)[-1]+1>cols.sum()+6:return None
        return min(7,round(int(green.sum())/85))

    def read(self,image,board):
        # The current HUD is calibrated on a 20:9 portrait phone. Other
        # screens retain rank play without side effects.
        if image.shape!=(1200,540,3) or len(board.enabled)!=4:
            return Situation()
        y=round(board.y*540/640)
        if abs(y-834)>6:
            return Situation()
        gray=cv.cvtColor(image,cv.COLOR_BGR2GRAY)
        slots=tuple(self.slot_skill(gray,x,y+24) for x in SLOTS)
        cpu=all(similarity(gray,self.cpu,x,y-70)>=.88 for x in SEATS)
        # Use only positive full-bar evidence. The button is dim while locked.
        ready=self.trigger(image,1080,2400) is not None
        targets=self.targets(gray,board,y)
        points=100 if self.fusion and similarity(gray,self.fusion['meter'],511,63)>=.95 else None
        return Situation(skills=slots,cpu_only=cpu,sp_ready=ready,sp_points=points,
                         fusion_targets=targets,fusion_target=bool(targets))

    def stable(self, first, previous, last, current):
        a,b=self.read(first,previous),self.read(last,current)
        if a==b:
            return a
        return Situation(skills=tuple(x if x==y else 'unknown' for x,y in zip(a.skills,b.skills)),
                         cpu_only=a.cpu_only and b.cpu_only,sp_ready=a.sp_ready and b.sp_ready)
