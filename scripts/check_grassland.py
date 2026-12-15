"""Check local navigation samples, including two colours of the unrelated friend button."""
from pathlib import Path
import cv2 as cv

from drapo.route import Route
from drapo.device import Frame, PACKAGE
from scripts.build_grassland import LABELS


def main():
    matched={name:key for key,(name,_) in LABELS.items()}
    matched.update({'normal-return':'everyone','returned-active':'everyone',
                    'communication-retry':'startup_retry',
                    'home-after-guide':'dungeon','home-level4':'dungeon','home-event':'dungeon',
                    'complete-pair':'everyone',
                    'everyone':'everyone'})
    ignored=['required-download','end-tutorial','boot-loading','battleStart',
             'tutorial-1','tutorial-drag','boss-next','boss-play','skill-dialogue',
             'free-hand-accepted','intro-select-beginner','intro-quest','guide-cards-intro',
             'deck-after-guide','deck-arrow','deck-menu','cards-1','cards-menu']
    route=Route('private/pve')
    count=0
    for key,expected in list(matched.items())+[(k,None) for k in ignored]:
        im=cv.imread('private/samples/'+key+'.png')
        if im is None:raise FileNotFoundError(key)
        for quality in (None,92,80):
            img=im if quality is None else cv.imdecode(
                cv.imencode('.jpg',im,[cv.IMWRITE_JPEG_QUALITY,quality])[1],1)
            hit=route.match(Frame(img,PACKAGE,1080,2400))
            assert (hit and hit[0])==expected,(key,quality,hit,expected)
            assert route.match(Frame(img//2,PACKAGE,1080,2400)) is None,key
            count+=2
    print(count,'labelled menu, skip and dimmed-dialogue checks passed')


if __name__=='__main__':
    main()
