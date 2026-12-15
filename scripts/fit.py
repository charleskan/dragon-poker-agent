"""Train compact rank features using annotated reference captures. No network I/O."""
import sys
from pathlib import Path
import cv2 as cv
import numpy as np
from drapo.vision import MODEL, ink, cue, thumb, HAND_X, normalize

root = Path(sys.argv[1])
def load(i):
    p = root / f'pve-sample-{i}.{"jpg" if i == 5 else "png"}'
    img = cv.imread(str(p))
    if img is None:
        raise FileNotFoundError(p)
    return normalize(img)

labels, features = [], []
def add(i, xs, y, ranks, w=22, h=16):
    im = ink(load(i))
    for x, r in zip(xs, ranks, strict=True):
        labels.append(r)
        features.append(thumb(im[y-h:y+h, x-w:x+w]))

add(3, HAND_X, 922, [4,12,8,11])
add(4, HAND_X, 922, [6,5,9,2])
add(1, HAND_X[:3], 922, [13,3,1])
add(5, [130], 832, [7])
add(4, [416], 568, [10], 20,14)
marker = cv.resize(cue(load(3)[722:752,270:370]), (40,12), interpolation=cv.INTER_AREA)
np.savez_compressed(MODEL, labels=np.uint8(labels), features=features, marker=marker)
