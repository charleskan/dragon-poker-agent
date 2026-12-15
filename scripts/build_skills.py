"""Extract small, non-personal HUD features from local, annotated battle samples."""
from pathlib import Path
import argparse
import cv2 as cv
import numpy as np

def build(out, root=Path('private')):
    def load(name):
        im=cv.imread(str(root/name),cv.IMREAD_GRAYSCALE)
        if im is None or im.shape!=(1200,540):
            raise ValueError('Expected a 540x1200 battle sample')
        return im
    guided=load('samples/boss-play.png')
    first=load('sp/runA/0068380.jpg')
    second=load('sp/runA/0127702.jpg')
    claw=load('sp/runD/0332645.jpg')
    menu=load('sp/runG/0264169.jpg')
    cast=cv.imread(str(root/'sp/runH/0403120.jpg'))
    if cast is None or cast.shape!=(1200,540,3):
        raise ValueError('Missing absolute skill example')
    features=dict(fire=guided[843:874,102:133],
                  thrust=first[843:874,102:133],
                  claw=claw[843:874,102:133],
                  forest=second[843:874,485:516],
                  full=first[56:70,489:533],
                  timer=first[719:735,218:257],
                  cpu=guided[756:773,70:101],
                  sp=guided[37:56,414:522],
                  sp_small=claw[37:56,414:522],
                  sp_mid=load('sp/runD/0294602.jpg')[37:56,414:522],
                  sp_big=load('sp/runD/0375633.jpg')[37:56,414:522],
                  sp_lead=load('sp/runG/0210326.jpg')[37:56,414:522],
                  sp_pulse=load('sp/runH/0362887.jpg')[37:56,414:522],
                  selected=load('sp/runH/0401075.jpg')[37:56,411:524],
                  banner=cv.inRange(cast[424:556,165:432],(143,143,143),(255,255,255)),
                  card_up=menu[84:108,403:529],
                  fifty=menu[146:169,403:529],
                  absolute=menu[207:230,403:529],
                  shuffle3=menu[267:290,403:529],
                  cost=menu[228:246,419:451])
    with out.open('xb') as f:
        np.savez_compressed(f,**features)

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('out',type=Path)
    build(p.parse_args().out)
