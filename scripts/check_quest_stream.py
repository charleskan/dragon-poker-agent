"""Use the production stream loop with recorded menus and an in-memory phone.

The event's final return to the difficulty picker and the STP balances are
simulated. No connection, credentials, on-disk logs or Android inputs.
"""
import asyncio
from threading import Event
from unittest.mock import patch

import av
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.quests import ROOT, read, select_route
from drapo.route import known_route
from drapo.stream import process
from drapo.semantic import Router
from scripts.farm import options
from portal.identity import Identity


class Recording:
    name='replay'
    path='/devices/replay'
    dropped=0

    def __init__(self,images,pages):
        self.number=0
        self.images=images
        self.pages=list(pages)
        self.clicks=[]
        self.events=[]
        self.seq=100
        self.time=100.

    def monotonic(self):
        return self.time

    def call(self,method,path,payload):
        assert (method,path,payload)==('POST',self.path+'/action',dict(op='app_info',package=PACKAGE))
        return {'data':{'foreground':True}}

    async def get(self,last,timeout):
        assert last==self.number
        assert self.number<150,(self.pages,self.events[-3:])
        self.number+=1
        self.time+=.4
        key=self.pages[0]
        if key=='event_clear':
            self.pages.pop(0)
        return self.number,self.images[key],self.time

    def act(self,action,*,frame):
        assert frame.seq==self.seq and action['op']=='tap'
        page=self.pages.pop(0)
        assert self.pages and page not in ('game_over','event_clear','revive','hint'),page
        if page=='party':
            # Next is on the right. The other button would spend more STP.
            assert 760<action['x']<820 and action['y']>2000,action
        self.seq+=1
        self.clicks.append(page)
        return {'seq':self.seq}


async def replay(scanned=None):
    base=known_route('private/pve','local')
    route=select_route(base,'ranma-easy',preview=True)
    frames={k:read(p) for k,p in route.samples.items()}
    if scanned:
        route=scanned
        route.departure_header=None
        route.departure_read=-100.
    frames['higher']=read(ROOT/'event/higher.png')
    frames['stalled']=frames['special'].copy()
    frames['stalled'][105:]=0
    frames['revised_cost']=frames['difficulty'].copy()
    frames['revised_cost'][315:334,355:381]=frames['difficulty'][430:449,355:381]
    with np.load(ROOT/'tests.npz',allow_pickle=False) as f:
        frames.update({k:f[k] for k in ('party','event_clear','result','level','game_over','hint','revive')})
    images={k:av.VideoFrame.from_ndarray(v,format='bgr24') for k,v in frames.items()}
    start=Frame(frames['start'],PACKAGE,1080,2400,100)
    entry=['start','daily_bonus',*route.steps]
    clear=['event_clear','level','result','party','difficulty']

    async def case(name,pages,reason,done=0,depart=0,*,funds=(50,44),finish=False,expire=False):
        source=Recording(images,pages)
        args=options(2)
        args.router=Router()
        args.calibrated=route
        args.finish_round=Event()
        args.idle=12
        def report(**data):
            source.events.append(data)
            if finish and data.get('page')=='depart':
                args.finish_round.set()
        args.report=report
        def allowed(label):
            return not (expire and label=='depart')
        with (patch('drapo.stream.time',source),patch.object(route,'balance',return_value=funds),
              patch.object(route,'open_for',side_effect=allowed)):
            actual=await process(source,source,start,args,Event())
        events=source.events
        assert [e['stopped'] for e in events if 'stopped' in e]==[reason],(name,events[-5:])
        assert actual==done==events[-1]['completed'],(name,events[-2:])
        assert source.clicks.count('depart')==depart,(name,source.clicks)
        assert [e['page'] for e in events if 'page' in e]==[
            {'level':'level_energy','result':'results','party':'teammates'}.get(k,k)
            for k in source.clicks]
        print(name,reason,'departed',depart,'completed',done)

    await case('Two wins',entry+clear+['depart']+clear,'run_limit',2,2)
    if scanned:
        await case('Detected activity after skipped menu',
                   ['start','special','difficulty','depart']+clear,'finish_round',1,1,finish=True)
        await case('Scanned title, wrong difficulty',entry[:-1]+['higher'],'no_recognized_action')
        await case('Redirect directly to confirmation',['special','depart'],'no_recognized_action')
        return
    await case('Finish after battle',entry+clear,'finish_round',1,1,finish=True)
    await case('Defeat',entry+['game_over'],'defeat',depart=1)
    await case('Defeat notice',entry+['hint'],'defeat',depart=1)
    await case('Revival declined',entry+['revive'],'no_recognized_action',depart=1)
    await case('Missing clear',entry+['result'],'clear_unverified',depart=1)
    await case('Second clear missing',entry+clear+['depart','result'],'clear_unverified',1,2)
    await case('Insufficient STP',entry,'stp_unavailable',funds=(23,44))
    await case('Unknown STP',entry,'stp_unverified',funds=None)
    await case('Revised cost',entry[:-2]+['revised_cost','depart'],'cost_changed',funds=(92,44))
    await case('Wrong confirmation',entry[:-1]+['higher'],'no_recognized_action')
    await case('Closed before OK',entry,'quest_closed',expire=True)

    # Exercise a real menu stall in the streaming loop. A delayed, read-only
    # diagnosis must not replay a tap or re-use an old confirmation.
    for first in (True,False):
        pages=['special','stalled','difficulty','depart']+clear if first else ['stalled']
        source=Recording(images,pages)
        args=options(1)
        args.calibrated=route
        args.identity=Identity.sora()
        args.report=lambda **data:source.events.append(data)
        seen=[]
        def advice(image):
            assert first and args.identity.owns(image)
            assert source.clicks==['special']
            assert source.pages.pop(0)=='stalled'
            source.time+=14
            seen.append(source.time)
            return 'rescan'
        args.router=Router(advisor=advice)
        with (patch('drapo.stream.time',source),patch.object(route,'balance',return_value=(50,44)),
              patch.object(route,'open_for',return_value=True)):
            result=await process(source,source,start,args,Event())
        assert len(seen)==int(first) and result==int(first), (source.events,seen)
        assert source.clicks==(['special','difficulty','depart','level','result','party'] if first else [])
        assert [e['stopped'] for e in source.events if 'stopped' in e]==[
            'run_limit' if first else 'unknown_screen']
    print('Stalled menu re-read after 14s mock advice. Pre-login stall stayed local.')
    from scripts.check_agent_stream import check, menu
    await check(route, images, start, entry)
    await menu(route, images, start, clear)


if __name__=='__main__':
    asyncio.run(replay())
