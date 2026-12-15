"""Cross-check each dispatched rank with private, chronologically sampled game frames."""
from pathlib import Path
import argparse
import json

import cv2 as cv
import numpy as np

from drapo.policy import LABELS
from drapo.vision import Reader, Board

REGIONS={
    'field':(slice(647,732),slice(38,498)),
    'cue':(slice(798,868),slice(199,341)),
    'hand':(slice(875,1033),slice(15,520)),
}


def compact(folder,log,dest):
    """Keep only the observations needed for the before/after assertions."""
    rows=list(verify(folder,log))
    if not rows or not all(r['before'] and r['after'] for r in rows):
        raise ValueError('Incomplete recording')
    samples=[r[k] for r in rows for k in ('before','after')]
    bands={key:[] for key in REGIONS}
    for name,_ in samples:
        image=cv.imread(str(folder/name))
        if image.shape!=(1200,540,3):
            raise ValueError('Unknown game layout')
        for key,roi in REGIONS.items():
            bands[key].append(image[roi].copy())
    dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with dest.open('xb') as stream:
        np.savez_compressed(stream,samples=np.asarray(samples),**bands)
    if rows!=list(verify(dest,log)):
        raise ValueError('Before/after verification changed')


def recording(folder):
    if folder.suffix=='.npz':
        with np.load(folder,allow_pickle=False) as bands:
            for index,(name,t) in enumerate(bands['samples'].tolist()):
                image=np.zeros((1200,540,3),dtype=np.uint8)
                for key,roi in REGIONS.items():
                    image[roi]=bands[key][index]
                yield name,t,image
    else:
        for line in (folder/'frames.txt').read_text().splitlines():
            name,t=line.split()
            yield name,t,cv.imread(str(folder/name))


def verify(folder, log):
    actions=[row for row in (json.loads(line) for line in log.read_text().splitlines()
                              if line.startswith('{')) if 'pick' in row and row.get('sent')]
    samples=recording(folder)
    reader=Reader()
    pending=None
    for item in actions:
        hand=tuple(LABELS.index(rank) for rank in item['hand'])
        field=tuple(LABELS.index(rank) for rank in item['field'])
        y=round(item['action']['y']*640/1080)-112
        board=Board(field,hand,y,0.)
        slot=item['pick']['slot']
        before=after=None
        while True:
            sample=pending if pending is not None else next(samples,None)
            pending=None
            if sample is None:break
            name,t,img=sample
            if not before:
                current=reader.read(img)
                if current and (current.field,current.hand)==(field,hand):
                    before=(name,t)
            elif float(t)-float(before[1])>12:
                pending=sample
                break
            elif reader.played(img,board,slot):
                if any(reader.played(img,board,s) for s in board.enabled if s!=slot):
                    raise ValueError('Ambiguous played slot')
                after=(name,t)
                break
        yield dict(hand=item['hand'],field=item['field'],chosen=item['pick']['rank'],
                   ack_ms=item['total_ms'],before=before,after=after)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('folders',nargs='+')
    args=parser.parse_args()
    for name in args.folders:
        if not name.isalnum():
            raise ValueError('Use a simple local folder name')
        source=Path('private/evidence')/(name+'.npz')
        if not source.is_file():
            source=Path('private')/name
        rows=list(verify(source,Path('private/session')/(name+'.jsonl')))
        for row in rows:
            print(name,row,flush=True)
        if not rows or any(not r['before'] or not r['after'] for r in rows):
            raise SystemExit('Incomplete evidence')
