"""Local regression/benchmark, no network, captures stay outside the deployment."""
import sys
from pathlib import Path
import time
import cv2 as cv
import numpy as np
from drapo.runtime import analyze
from drapo.vision import Reader

root = Path(sys.argv[1])
read = Reader()
def sample(i):
    frame = cv.imread(str(root/f'pve-sample-{i}.{"png" if i in [1,3,4] else "jpg"}'))
    if frame is None:
        raise ValueError(i)
    return frame

samples = [
    (sample(3), (11,12,1), (4,12,8,11)),
    (sample(4), (3,9,10,10), (6,5,9,2)),
    (sample(20)[23:490,838:1148], (), (4,9,5,7))
]
for i in (1,5,8):
    assert read.read(sample(i)) is None, i
print('3 non-actionable captures skipped')
for im, field, hand in samples:
    b = read.read(im)
    assert b and b.field == field and b.hand == hand, read.detail
    print('verified',field,hand)
accepted, rejected = 0,0
for im, field, hand in samples:
    for w in (360,480,540,640,720,1080):
        f=cv.resize(im,(w,round(w*len(im)/im.shape[1])))
        for quality in [70,85,95]:
            data = cv.imencode('.jpg', f, [cv.IMWRITE_JPEG_QUALITY,quality])[1]
            result = read.read(cv.imdecode(data,1))
            if result is None:
                rejected += 1
                continue
            assert result.field == field and result.hand == hand, result
            accepted += 1
print('same-source variations, matched / skipped',accepted,rejected)
# Simulate 1080x2400 provider coordinates, observed at 720x1600.
positive=negative=0
fixtures = samples+[(sample(i),None,None) for i in (1,5,8)]
for im, field, hand in fixtures:
    im=cv.resize(im,(720,round(720*len(im)/im.shape[1])))
    gap=1600-len(im)
    for top in (0,gap//2,gap):
        screen=cv.copyMakeBorder(im,top,gap-top,0,0,cv.BORDER_CONSTANT)
        for quality in (70,85,95):
            jpg=cv.imencode('.jpg',screen,[cv.IMWRITE_JPEG_QUALITY,quality])[1]
            board=read.read(cv.imdecode(jpg,1))
            if field is None:
                assert board is None,board
                negative+=1
            else:
                assert board and (board.field,board.hand)==(field,hand),(field,top,quality,read.detail)
                swipe=board.swipe(1,1080,2400)
                assert 1.5*top<swipe['y2']<swipe['y']<1.5*(top+len(im))
                positive+=1
print('20:9 simulated screen, actionable / rejected non-turns',positive,negative)
timings=[]
for _ in range(30):
    for im, field, hand in samples:
        start=time.perf_counter()
        board=read.read(im)
        analyze(board,'mixed',im.shape[1],im.shape[0])
        timings.append(1000*(time.perf_counter()-start))
print('CPU only, decode/network excluded, n=90, p50/p95 ms',np.round(np.percentile(timings,[50,95]),1))
