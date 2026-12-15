"""Check labelled turns and the real SP menu. No networking or live inputs."""
from pathlib import Path
import cv2 as cv
from drapo.skills import SkillReader
from drapo.tactics import choose
from drapo.vision import Reader
from drapo.runtime import Gate


def verify(root=Path('private')):
    r=Reader()
    s=SkillReader()
    labelled={(13,3,12,4):((1,),1),(8,1,10,5):((2,4),4)}
    runs={h:[] for h in labelled}
    for path in sorted((root/'sp/runA').glob('*.jpg')):
        image=cv.imread(str(path))
        b=r.read(image)
        if not b:continue
        known,pick=labelled[b.hand]
        state=s.read(image,b)
        badges=tuple(i for i,k in enumerate(state.skills,1) if k=='attack')
        assert set(badges)<=set(known) and state.cpu_only,path
        if badges==known:
            assert choose(b,'mixed',state)[0]['slot']==pick
        ticks=s.ticks(image,b)
        assert ticks is not None,path
        runs[b.hand].append((ticks,badges==known,state.sp_ready))
    for hand,history in runs.items():
        bars=[row[0] for row in history]
        assert bars and bars[0]>=5 and bars[-1]==0 and bars==sorted(bars,reverse=True)
        assert sum(hit and ready for _,hit,ready in history)>=len(bars)-2
        print('hand',hand,'readable frames',len(bars),'all marked skills',
              sum(hit for _,hit,_ in history),'time bars',bars[0],'to',bars[-1])
    negatives=0
    for path in (root/'bossC').glob('*.jpg'):
        image=cv.imread(str(path))
        b=r.read(image)
        if b:
            assert 'attack' not in s.read(image,b).skills
            negatives+=1
    assert negatives>0
    print('Unmarked hand frames',negatives)
    lead=Gate()
    opened=0
    closed=0
    dealt=[]
    for path in sorted((root/'sp/runG').glob('*.jpg')):
        ms=int(path.stem)
        if not (207620<=ms<=217223 or 260000<=ms<=269999):
            continue
        image=cv.imread(str(path))
        b=r.read(image)
        if ms<220000:
            ticks=s.ticks(image,b) if b else None
            if lead.update(b,r.detail.get('marker',0.),ms/1000,full_timer=(ticks or 0)>=6):
                dealt.append((ms,b.hand,ticks))
        matches=ms in (262982,263803,264169)
        assert s.menu_visible(image)==matches,path
        for name,y in (('absolute',448),('shuffle3',568)):
            action=s.selection(image,name)
            expected=dict(op='tap',x=932,y=y) if matches else None
            assert action==expected,(path,action)
        if matches:
            assert b and s.read(image,b).cpu_only and not s.trigger(image,1080,2400)
            assert not any(s.selection(image,name) for name in ('fifty','card_up'))
            # Swapping two rows must not turn a targeted skill into a blind tap.
            wrong=image.copy()
            wrong[196:256]=image[136:196]
            assert s.selection(wrong,'absolute') is None
            for zone in (slice(32,74),slice(77,130),slice(135,193),slice(194,254)):
                obscured=image.copy()
                obscured[zone,393:]=0
                assert s.selection(obscured,'absolute') is None
            opened+=1
        else:
            closed+=1
    assert opened==3 and closed>20
    assert len(dealt)==1 and dealt[0][1:]==((2,3,8,7),7),dealt
    print('One delayed deal',dealt[0][0],'SP menu open',opened,'closed',closed)
    selection=[]
    for name in ('0222000','0222221','0222432'):
        img=cv.imread(str(root/f'sp/runH/{name}.jpg'))
        assert s.menu_visible(img)
        selection.append(bool(s.selection(img,'absolute')))
    assert selection==[False,True,True],selection
    print('Tutorial pointer, then two unobstructed menu frames',selection)


if __name__=='__main__':
    verify()
