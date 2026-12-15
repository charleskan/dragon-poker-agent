"""Local WebRTC round trip with two peers, without external ICE or cloud phone credentials."""
import asyncio
import time
from pathlib import Path
import sys
import cv2 as cv
from av import VideoFrame
from aiortc import VideoStreamTrack, RTCPeerConnection
from drapo.stream import Latest, video_peer, ice_config
from drapo.vision import Reader

class TestTrack(VideoStreamTrack):
    def __init__(self,image):
        super().__init__()
        self.im=image
    async def recv(self):
        pts,base=await self.next_timestamp()
        frame=VideoFrame.from_ndarray(self.im,format='bgr24')
        frame.pts=pts
        frame.time_base=base
        return frame

async def main(path):
    frame=cv.imread(str(path/'pve-sample-3.png'))
    assert frame is not None
    a=video_peer(ice_config({}))
    b=RTCPeerConnection(configuration=ice_config({}))
    b.addTrack(TestTrack(frame))
    live=Latest()
    tasks=[]
    async def drain(track):
        while True:
            live.put(await track.recv(),time.monotonic())
    @a.on('track')
    def new_track(track):
        tasks.append(asyncio.create_task(drain(track)))
    try:
        await a.setLocalDescription(await a.createOffer())
        await b.setRemoteDescription(a.localDescription)
        await b.setLocalDescription(await b.createAnswer())
        await a.setRemoteDescription(b.localDescription)
        n,video,ts=await live.get(0,8.)
        await asyncio.sleep(.28)
        m,video2,ts2=await live.get(n)
        assert m>n+1 and ts2>ts
        board=Reader().read(video2.to_ndarray(format='bgr24'))
        assert board and board.hand==(4,12,8,11) and board.field==(11,12,1)
        print('WebRTC loopback latest sample',m,'hand',board.hand,'field',board.field)
    finally:
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        await a.close()
        await b.close()

if __name__=='__main__':
    asyncio.run(main(Path(sys.argv[1])))
