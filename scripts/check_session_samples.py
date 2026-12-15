"""Replay the first private PvE recording. No network, output images or account data."""
from collections import Counter
from pathlib import Path

import cv2 as cv

from drapo.runtime import analyze
from drapo.vision import Reader


SIX = ((6, 6), (11, 2, 6, 13), (3,), 3)
ACE = ((1,), (1, 6, 3, 9), (1,), 1)
EIGHT = ((9,), (3, 8, 5, 9), (1, 2, 3, 4), 2)


def main(root=Path('private')):
    reader=Reader()
    def replay(path):
        img=cv.imread(str(path))
        if img is None:
            raise ValueError(f'Image unavailable: {path.name}')
        board=reader.read(img)
        if board:
            pick=analyze(board,'cpu',1080,2400)['pick']
            return board.field,board.hand,board.enabled,pick['slot']
    for name,expected in {
            'tutorial-drag':SIX,'boss-play':ACE,'boss-next':None,
            'skill-dialogue':None,'first-clear':None,'end-tutorial':None,
            'clear-proof':None,'free-hand-accepted':None,'required-download':None,
            'intro-area':None,'intro-quest':None,'battleStart':None}.items():
        observed=replay(root/'samples'/(name+'.png'))
        assert observed==expected,(name,observed,expected)
    print('12 manually labelled screens passed')
    totals=Counter()
    for dirname,expected in {'introA':SIX,'bossA':None,'bossB':ACE,'bossC':EIGHT}.items():
        # These are correlated frames from the same turns. Partial reads
        # are allowed to skip. Accepted reads must be exactly the target.
        counts=Counter()
        for file in sorted((root/dirname).glob('*.jpg')):
            result=replay(file)
            assert result is None or result==expected,(file.name,result)
            counts['decision' if result else 'skipped']+=1
        assert counts and (expected is None or counts['decision']>=2),dirname
        print(dirname,dict(counts))
        totals.update(counts)
    print('frames',sum(totals.values()),dict(totals))


if __name__=='__main__':
    main()
