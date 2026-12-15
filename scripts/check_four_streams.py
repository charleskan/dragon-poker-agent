"""Four local video calls exercise the game decision path, with no live account or input."""
import asyncio
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from types import SimpleNamespace
from threading import Event
import sys
import time
import cv2 as cv
from aiortc import RTCPeerConnection

from drapo.device import Frame,PACKAGE
from drapo.policy import warm_policy
from drapo.semantic import Router
from drapo.stream import Latest,video_peer,ice_config,process
from scripts.check_video import TestTrack


class SimulatedPhone:
    def __init__(self,name):
        self.name=name
        self.calls=[]
        self.path='/devices/'+name
    def call(self,method,path,payload):
        assert method=='POST' and path==self.path+'/action'
        assert payload==dict(op='app_info',package=PACKAGE)
        time.sleep(.675)
        return dict(data=dict(foreground=True))
    def act(self,action,*,frame):
        assert frame.package==PACKAGE and frame.seq==73
        self.calls.append(action)
        return dict(seq=74)


async def exercise(i,folder):
    source=cv.imread(str(folder/f'pve-sample-{3+i%2}.png'))
    assert source is not None
    source=cv.copyMakeBorder(source,143,143,0,0,cv.BORDER_CONSTANT)
    phone=SimulatedPhone(f'local-video-{i}')
    initial=Frame(source,PACKAGE,1080,2400,73)
    live=Latest()
    receiver=video_peer(ice_config({}))
    sender=RTCPeerConnection(configuration=ice_config({}))
    tasks=[]
    sender.addTrack(TestTrack(source))
    async def drain(track):
        while True:
            live.put(await track.recv(),time.monotonic())
    @receiver.on('track')
    def consume(track):
        tasks.append(asyncio.create_task(drain(track)))
    try:
        await receiver.setLocalDescription(await receiver.createOffer())
        await sender.setRemoteDescription(receiver.localDescription)
        await sender.setLocalDescription(await sender.createAnswer())
        await receiver.setRemoteDescription(sender.localDescription)
        args=SimpleNamespace(route=Path('tests/none'),seconds=7,limit=1,idle=6,
                             team='mixed',execute=True,router=Router())
        await process(phone,live,initial,args,Event())
        assert args.router.counts['local']>0 and not args.router.counts.get('codex')
        assert len(phone.calls)==1, (i,phone.calls)
        action=phone.calls[0]
        assert action['op']=='swipe' and action['x']==round((244,396)[i%2]*1080/640) and action['y2']<action['y'],action
        return action['x']
    finally:
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        await receiver.close()
        await sender.close()


async def main(folder):
    warm_policy('mixed')
    logs=io.StringIO()
    try:
        with redirect_stdout(logs):
            slots=await asyncio.gather(*(exercise(i,folder) for i in range(4)))
    finally:
        print(logs.getvalue())
    print('Local calls, synthetic 675ms foreground check, mock inputs:',slots)


if __name__=='__main__':
    asyncio.run(main(Path(sys.argv[1])))
