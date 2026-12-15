"""Run the controller on two masked, recorded SP turns without a device.

The source holds each saved frame until a mock gesture advances it. This
checks recognition, sequencing and cancellation, not transport latency.
"""
import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import patch

import cv2 as cv

from drapo.device import Frame, PACKAGE
from drapo.stream import process
from drapo.semantic import Router
from drapo.skills import SkillReader

ROOT=Path('private')
SAMPLES=ROOT/'sp'/'runH'


def image(name):
    path=SAMPLES/(name+'.jpg') if name.isdigit() else ROOT/'samples'/(name+'.png')
    data=cv.imread(str(path))
    if data is None:raise FileNotFoundError(name)
    return data


class Playback:
    name='offline'
    path='/offline'
    dropped=0

    def __init__(self,sequence):
        self.pictures=[image(name) for name in sequence]
        self.number=0
        self.actions=[]
        self.events=[]
        self.stop=Event()

    async def get(self,previous,timeout):
        await asyncio.sleep(.075)
        self.number+=1
        return self.number,self.pictures[len(self.actions)],time.monotonic()

    def act(self,action,*,frame):
        assert frame.seq==100+len(self.actions)
        assert len(self.actions)+1<len(self.pictures)
        self.actions.append(action)
        return {'seq':frame.seq+1}

    def call(self,method,path,payload):
        assert (method,path,payload)==('POST','/offline/action',dict(op='app_info',package=PACKAGE))
        return {'data':{'foreground':True}}

    def record(self,**msg):
        self.events.append(msg)
        if msg.get('sp_result') or msg.get('sp')=='hand_unconfirmed':
            self.stop.set()

    async def play(self):
        args=SimpleNamespace(launch=True,grassland=True,seconds=9,idle=5,runs=1,limit=12,
                            route=ROOT/'pve',execute=True,sp='both',team='mixed',report=self.record)
        args.router=Router()
        first=Frame(self.pictures[0],PACKAGE,1080,2400,100)
        def restored(pic,w,h,seq):
            return replace(first,image=pic,seq=seq)
        with patch('drapo.stream.as_frame',side_effect=restored):
            await process(self,self,first,args,self.stop)


async def main():
    route=['home-event','everyone-static','area-static','stage-static','quest-start']
    reader=SkillReader()
    for slot,hand,menu,armed,cast in [(1,'0398328','0399686','0401075','0403120'),
                                      (3,'0447904','0449175','0450527','0455949')]:
        case=Playback(route+[hand,menu,armed,cast])
        await case.play()
        rows=case.events
        assert [r.get('page') for r in rows if 'page' in r]==[
            'dungeon','everyone','area','stage','grassland']
        assert [r.get('sp') for r in rows if 'sp' in r]==['open','absolute','armed']
        assert [r['pick']['slot'] for r in rows if 'pick' in r]==[slot]
        assert [r['sp_result'] for r in rows if 'sp_result' in r]==['banner_seen']
        assert rows[-1]['confirmed_cards']==1
        assert [a['op'] for a in case.actions]==['tap']*7+['swipe']
        print('Replayed menu, absolute, confirmed slot and SP banner',slot)
    blocked=Playback(route+['0398328','0222000'])
    await blocked.play()
    assert len(blocked.actions)==6
    assert [r['sp'] for r in blocked.events if 'sp' in r]==['open','menu_unconfirmed','hand_unconfirmed']
    assert not reader.cast_banner(image('0415800'))
    assert not reader.cast_banner(image('0467712'))
    print('Mismatched hand stopped after menu. Scoring captions were not mistaken for casts.')


if __name__=='__main__':
    asyncio.run(main())
