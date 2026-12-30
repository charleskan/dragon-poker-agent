from dataclasses import dataclass
from collections import Counter
from pathlib import Path
import cv2 as cv
import numpy as np

cv.setNumThreads(1)
MODEL = Path(__file__).resolve().parents[1] / "model" / "pve.npz"
HAND_X = (128, 280, 432, 584)
FIELD_X = tuple(range(160, 545, 64))
CONFIRMATION_STAGES = ("slot_not_empty", "other_hand_unverified", "field_incomplete", "selected_rank_shortfall")


def normalize(image):
    h, w = image.shape[:2]
    return cv.resize(image, (640, round(h * 640 / w)), interpolation=cv.INTER_AREA)


def _card_body(screen, y, x):
    return screen[y+50:y+155, x-90:x+15]


def hand_motion(first, previous, last, current, slot):
    if (first is last or first.shape != last.shape or first.ndim != 3 or first.shape[2] != 3
            or first.dtype != np.uint8 or last.dtype != np.uint8
            or type(slot) is not int or slot not in (1, 2, 3, 4)):
        return
    a, b = normalize(first), normalize(last)
    if any(type(y) is not int or y < 207 or y + 207 > len(a) for y in (previous.y, current.y)):
        return
    values = [round(float(cv.absdiff(_card_body(a, previous.y, x), _card_body(b, current.y, x)).mean()))
              for x in HAND_X]
    selected = values.pop(slot - 1)
    return [selected, sorted(values)[1]]


def cue(image):
    return cv.inRange(image, (0, 105, 200), (118, 255, 255))


def dialogue_waiting(screen, cue_y=None):
    strip=screen[:,590:636]
    fg=(strip.min(axis=2)>165).astype('uint8')
    _,_,boxes,_=cv.connectedComponentsWithStats(fg)
    for x,y,w,h,size in boxes[1:]:
        if not (11<=w<=20 and 8<=h<=18 and 44<=size<=190 and 16<=x+w/2<=36):
            continue
        mask=fg[y:y+h,x:x+w]
        if mask[:3].mean()<.64 or mask[-3:].mean()>.49:
            continue
        if screen[max(0,y-16):y+h,542:585].mean()<90:
            return True
    if cue_y is not None and cue_y >= 837:
        panel=screen[cue_y-837:cue_y-694]
        portrait=panel[:,:150].astype('int16')
        text=panel[:,172:598]
        if (portrait[:,:,2]-portrait[:,:,1]>75).sum()>2100 and text.mean()<75:
            white=text.min(axis=2)>156
            def line(y):
                return white[y:y+14].sum()>550
            if line(35) and line(62) and line(89):
                return True
            if line(49) and line(76) and not line(22) and not line(103):
                return white[45:110,280:].sum()<45
    return False


def ink(image):
    low = image.min(axis=2)
    return cv.GaussianBlur(cv.convertScaleAbs(np.maximum(low.astype('int16') - 90, 0),
                                             alpha=1.55), (3, 3), 0)


def thumb(pixels):
    return cv.resize(pixels, (20, 14), interpolation=cv.INTER_AREA)


@dataclass(frozen=True)
class Board:
    field: tuple
    hand: tuple
    y: int
    confidence: float
    enabled: tuple = (1,2,3,4)

    def swipe(self, slot, w, h):
        if slot not in (1, 2, 3, 4) or slot not in self.enabled:
            raise ValueError("invalid slot")
        x = round((HAND_X[slot - 1] - 36) * w / 640)
        y1, y2 = (round((self.y + delta) * w / 640) for delta in (112, -103))
        if not 0 < y2 < y1 < h:
            raise ValueError("outside game")
        return dict(op="swipe", x=x, y=y1, x2=x, y2=y2, ms=165)


class Reader:
    def __init__(self, path=MODEL):
        with np.load(path, allow_pickle=False) as model:
            self.labels = model['labels']
            self.templates = [cv.resize(m, (44, 32), interpolation=cv.INTER_CUBIC)
                              for m in model["features"]]
            self.marker = cv.resize(model["marker"], (100, 30))
        self.detail = {}

    def find_marker(self, screen):
        h = len(screen)
        if not 850 <= h <= 1700:
            return 0, 0.
        y0 = max(330, min(540, h // 2 - 60))
        region = cue(screen[y0:h - 202, 246:394])
        response = cv.matchTemplate(region, self.marker, cv.TM_CCOEFF_NORMED)
        _, best, _, (_, dy) = cv.minMaxLoc(response)
        return y0 + dy + 15, best

    def rank(self, pixels, x, y, size, dy=11):
        half_w, half_h = size
        area = pixels[y-half_h-dy:y+half_h+dy, x-half_w-6:x+half_w+6]
        scaled = cv.resize(area, (round(area.shape[1]*22/half_w),
                                  round(area.shape[0]*16/half_h)))
        best = {}
        for label, t in zip(self.labels, self.templates):
            _, v, _, (left, top) = cv.minMaxLoc(cv.matchTemplate(scaled, t, cv.TM_CCOEFF_NORMED))
            r = int(label)
            if r not in best or best[r][0] < v:
                best[r] = (v, left, top, t)
        winner, other = sorted(best, key=lambda i: -best[i][0])[:2]
        p, left, top, template = best[winner]
        q, _, _, runner = best[other]
        gap = p - q
        if p > .9 and .015 <= gap < .055:
            patch = scaled[top:top+32,left:left+44]
            mask = cv.absdiff(template,runner) > 100
            if mask.sum() >= 25:
                delta = (cv.absdiff(patch,runner)[mask].mean() -
                         cv.absdiff(patch,template)[mask].mean())
                if delta > 42:
                    gap += .03
                elif delta < 0:
                    gap = 0.
        return winner, round(p, 3), round(gap, 3)

    def played(self, frame, previous, slot, *, observation=None):
        if slot not in previous.enabled or len(previous.enabled)!=4:
            return False
        screen=normalize(frame)
        y=previous.y
        if y<207 or y+207>len(screen):
            return False
        x=HAND_X[slot-1]
        area=_card_body(screen,y,x)
        confirmed = None
        if (area.max(axis=2)>110).mean()>.07:
            self.detail["confirmation_stage"] = 1
            if observation is None:
                return False
            confirmed = False

        def verified(hit):
            return hit[1] >= .79 and hit[2] >= .041

        try:
            pixels=ink(screen[y-207:y+225])
            others = True
            for i,hx in enumerate(HAND_X,1):
                if i==slot:
                    continue
                hit=self.rank(pixels,hx,392,(22,16),18)
                known = verified(hit)
                if not known or hit[0]!=previous.hand[i-1]:
                    if confirmed is None:
                        self.detail["confirmation_stage"] = 2
                        if observation is None:
                            return False
                        confirmed = False
                    if known:
                        others = False
                        break
                    others = None
            selected = previous.hand[slot-1]
            need=Counter(previous.field+(selected,))
            if confirmed is None:
                self.detail["confirmation_stage"] = 3
            for start in (96,160):
                values=[self.rank(pixels,fx,38,(20,14),18) for fx in range(start,609,128)]
                ranks=Counter(hit[0] for hit in values if verified(hit))
                missing = need-ranks
                if not missing:
                    break
                if confirmed is None and len(missing) == 1 and missing[selected] == 1:
                    self.detail["confirmation_stage"] = 4
            if confirmed is None:
                confirmed = not missing
            if observation is not None:
                hit=self.rank(pixels,x,392,(22,16),18)
                state = "unknown" if not verified(hit) else "same" if hit[0] == selected else "other"
                observation.update(slot=state, others=others, field=not missing)
        except Exception:
            if confirmed is None:
                raise
        return confirmed

    def read(self, frame):
        self.detail = {}
        if frame is None or frame.ndim != 3 or frame.shape[0] < frame.shape[1]:
            return None
        screen = normalize(frame)
        y, m = self.find_marker(screen)
        self.detail = dict(y=y, marker=round(m, 3))
        if m < .66:
            return None
        if dialogue_waiting(screen,y):
            self.detail['dialogue']=True
            return None
        start = y - 207
        pixels = ink(screen[start:y + 225])
        glyphs = [screen[y+164:y+204,x-20:x+20].min(axis=2) for x in HAND_X]
        whites = [float(np.percentile(g,98)) for g in glyphs]
        enabled = tuple(i+1 for i,v in enumerate(whites) if v>=165.)
        if not enabled or any(v<54 or 123<v<165 for v in whites):
            return None
        hand = []
        for i,x in enumerate(HAND_X):
            if i+1 in enabled:
                rank = self.rank(pixels,x,392,(22,16),18)
            else:
                patch = screen[y+148:y+220,x-32:x+32]
                corrected = ink(cv.convertScaleAbs(patch,alpha=245./whites[i]))
                rank = self.rank(corrected,32,37,(22,16),18)
                if rank[1]<.88 or rank[2]<.05:
                    return None
            hand.append(rank)
        self.detail['enabled']=enabled
        field = [self.rank(pixels, x, 38, (20,14), 18) for x in FIELD_X]
        self.detail.update(hand=hand, field=field)
        confident = lambda t: t[1] >= .77 and t[2] >= .041
        if not all(map(confident, hand)) or len(set(t[0] for t in hand)) != 4:
            return None
        indices = [i for i, t in enumerate(field) if confident(t)]
        if not indices and len(enabled)<4:
            return None
        if indices not in ([], [3], [2,4], [1,3,5], [0,2,4,6]):
            return None
        if any(t[1] > .61 and i not in indices for i, t in enumerate(field)):
            return None
        cards = [field[i] for i in indices]
        return Board(tuple(t[0] for t in cards), tuple(t[0] for t in hand),
                     y, round(min([m] + [t[1] for t in cards+hand]), 3),enabled)
