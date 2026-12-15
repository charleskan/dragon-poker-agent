"""Calibrate a bounded normal-dungeon route from this phone's private captures."""
import argparse
from pathlib import Path
import tempfile

import cv2 as cv

from drapo.device import Frame, PACKAGE
from drapo.route import teach, Route


# Annotations are in the 360-wide preview. They define crops, never taps.
# A generic OK is usable only with both stage names and the deck selector.
LABELS={
    'start':('title-live',[(100,579,175,31),(33,371,288,62)]),
    'startup_retry':('startup-retry',[(131,335,96,17),(143,430,69,31)]),
    'startup_timeout':('startup-timeout',[(128,335,100,17),(143,430,69,31),
                                         (70,374,138,17)]),
    # Event ribbons move across the top of the three menu buttons.
    'dungeon':('home-normal',[(130,614,95,29),(10,614,98,29),(247,614,96,29),
                              (32,22,36,15)]),
    'everyone':('everyone-static',[(53,365,236,28),(75,184,204,29)]),
    'area':('area-static',[(181,71,125,41),(180,182,69,30),(180,121,61,18)]),
    'stage':('stage-static',[(181,71,125,41),(182,175,107,17),(180,125,70,27),
                             (181,207,92,17)]),
    'grassland':('quest-start',[(119,98,122,19),(237,423,72,35),(138,126,84,17),
                                (148,425,68,32)]),
    'results':('normal-clear',[(23,98,66,15),(110,716,139,31),(177,347,92,16)]),
    'level_energy':('level-energy',[(132,332,98,18),(143,425,69,32),
                                    (115,369,130,37)]),
    'teammates':('party-next',[(110,77,143,20),(110,716,139,31)]),
}


def build(folder,root=Path('private/samples')):
    for label,(name,boxes) in LABELS.items():
        path=root/(name+'.png')
        image=cv.imread(str(path))
        if image is None or image.shape[:2] not in ((1200,540),(800,360)):
            raise ValueError(f'Need a 20:9 game-only sample {name}')
        teach(image,[[round(i*image.shape[1]/360) for i in box] for box in boxes],
              folder/(label+'.npz'),local=True)
    route=Route(folder)
    for label,(name,_) in LABELS.items():
        image=cv.imread(str(root/(name+'.png')))
        match=route.match(Frame(image,PACKAGE,1080,2400))
        if not match or match[0]!=label:
            raise ValueError(f'Label {label} ambiguous on {name}')


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--out',type=Path,default=Path('private/pve'))
    args=parser.parse_args()
    if args.out.exists():
        raise SystemExit('Destination exists. Choose a fresh directory.')
    args.out.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out.parent) as tmp:
        folder=Path(tmp)/'route'
        build(folder)
        folder.rename(args.out)
    print(f'Calibrated {len(LABELS)} labels in {args.out}')


if __name__=='__main__':
    main()
