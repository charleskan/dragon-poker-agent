"""Optional visual navigation. Match both the page heading and a distinctive button."""
from pathlib import Path
import re
import cv2 as cv
import numpy as np
from .vision import normalize

LABEL_COUNTS={'start':2,'startup_retry':2,'startup_timeout':3,'dungeon':4,
              'everyone':2,'area':3,'stage':4,'grassland':4,'level_energy':3,
              'results':3,'teammates':2}
GRASSLAND=frozenset(LABEL_COUNTS)


def known_route(folder, name):
    """Resolve a private profile per phone before starting any paid leases."""
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}',name):
        raise ValueError('Invalid cloud phone name for this route')
    target=Path(str(folder).replace('{phone}',name))
    route=Route(target)
    if set(route.pages)!=GRASSLAND or set(route.anchors)!=GRASSLAND:
        raise ValueError('Incomplete or unexpected normal-dungeon route')
    for key,labels in route.pages.items():
        anchors=route.anchors[key]
        if (anchors.shape!=(len(labels),2) or len(labels)!=LABEL_COUNTS[key]
                or anchors.dtype!=np.int32):
            raise ValueError('Invalid route layout')
        for (x,y),t in zip(anchors,labels):
            if (t.dtype!=np.uint8 or t.ndim!=2 or min(t.shape)<16 or t.std()<25
                    or x<0 or y<0 or int(x)+t.shape[1]>640 or int(y)+t.shape[0]>1423):
                raise ValueError('Invalid calibration label')
    return route


def teach(image, boxes, dest, *, local=False):
    dest = Path(dest)
    if not re.fullmatch('[A-Za-z0-9_-]{1,48}', dest.stem):
        raise ValueError('Use a short, unique name')
    crops,anchors=labels(image,boxes)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open('xb') as out:
        np.savez_compressed(out, heading=crops[0], button=crops[1],
                            **({'anchors':anchors} if local else {}),
                            **{f'context{i}':v for i,v in enumerate(crops[2:])})


def labels(image, boxes):
    """Extract page labels for file calibration or an in-memory quest route."""
    h, w = image.shape[:2]
    screen = cv.cvtColor(normalize(image), cv.COLOR_BGR2GRAY)
    crops = []
    anchors = []
    if not 2 <= len(boxes) <= 4:
        raise ValueError('Need a heading, button and at most two context labels')
    for x, y, bw, bh in boxes:
        if min(x,y) < 0 or x+bw > w or y+bh > h:
            raise ValueError('Box outside screen')
        x, y, bw, bh = [round(i * 640/w) for i in (x, y, bw, bh)]
        crop = screen[y:y+bh,x:x+bw]
        if bw < 32 or bh < 16 or crop.std() < 25:
            raise ValueError('Select a distinct label with high contrast')
        crops.append(crop)
        anchors.append((x,y))
    return tuple(crops),np.int32(anchors)


class Route:
    # On a rotating list the row can move, but all of its labels must move
    # together. The first label remains a fixed page/role check.
    moving_rows=frozenset()
    def __init__(self, folder):
        self.pages = {}
        self.anchors = {}
        for path in sorted(Path(folder).glob('*.npz')):
            with np.load(path, allow_pickle=False) as record:
                self.pages[path.stem] = (record['heading'],record['button'],
                    *(record[k] for k in sorted(record.files) if k.startswith('context')))
                if 'anchors' in record:
                    self.anchors[path.stem]=record['anchors']

    @staticmethod
    def locate(image, template):
        h, w = template.shape
        if h > len(image) or w > image.shape[1]:
            return None
        scores = cv.matchTemplate(image, template, cv.TM_CCOEFF_NORMED)
        _, peak, _, (x,y) = cv.minMaxLoc(scores)
        if peak < .93:
            return None
        # Normalized correlation alone will also match a dimmed background
        # behind a modal. Reject changes in absolute contrast and luminance.
        patch=image[y:y+h,x:x+w]
        if cv.absdiff(patch,template).mean()>20 or patch.std()<.78*template.std():
            return None
        scores[max(0,y-h//2):y+h//2+1, max(0,x-w//2):x+w//2+1] = -1
        if scores.max() > peak - .06:
            return None
        return x+w//2, y+h//2

    def match(self, frame):
        if not self.pages:
            return None
        source = cv.cvtColor(normalize(frame.image), cv.COLOR_BGR2GRAY)
        found = []
        for name, templates in self.pages.items():
            coords=[]
            row_shift=0
            for index,template in enumerate(templates):
                left=top=0
                roi=source
                if name in self.anchors:
                    # The optional local mode is for this specific phone layout.
                    # Search around the sample. Never tap the recorded coordinates.
                    x,y=map(int,self.anchors[name][index])
                    radius=90
                    if name in self.moving_rows:
                        if index==1:
                            radius=source.shape[0]
                        elif index>1:
                            y+=row_shift
                            radius=6
                    # The party screen can put "play again" beside Next. Keep
                    # the heading check and find the *unique* red Next label
                    # anywhere on that bottom row, never press the old centre.
                    wide=name=='teammates' and index==1
                    left=0 if wide else max(0,x-55)
                    right=source.shape[1] if wide else x+template.shape[1]+55
                    top=max(0,y-radius)
                    roi=source[top:y+template.shape[0]+radius,left:right]
                target=self.locate(roi,template)
                if target is None:
                    break
                coords.append((target[0]+left,target[1]+top))
                if name in self.moving_rows and index==1:
                    row_shift=target[1]+top-template.shape[0]//2-y
                    if not 122<=coords[1][1]<=1225:
                        break
            else:
                target=coords[1]
                x,y = [round(i*frame.width/640) for i in target]
                found.append((name, dict(op='tap', x=x, y=y)))
        return found[0] if len(found) == 1 else None
