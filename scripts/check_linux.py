"""Compare local Docker runtimes on the same game samples. No network or API key."""
import base64
import json
import os
from pathlib import Path
import subprocess


PROBE="""
import av
import cv2 as cv
import numpy as np
import base64,json,platform,sys,time
from pathlib import Path
from drapo.route import known_route
from drapo.stream import as_frame
from drapo.vision import Reader
reader=Reader()
route=known_route('/route','test')
for expected,b64 in json.load(sys.stdin).items():
    img=cv.imdecode(np.frombuffer(base64.b64decode(b64),dtype=np.uint8),cv.IMREAD_COLOR)
    large=cv.resize(img,(1080,2400))
    decoded=av.VideoFrame.from_ndarray(large,format='bgr24').reformat(format='yuv420p')
    measurements=[]
    for _ in range(11):
        start=time.perf_counter()
        frame=as_frame(decoded,1080,2400,1)
        assert reader.read(frame.image) is None
        marker=reader.detail.get('marker',0.)
        hit=route.match(frame) if marker<.58 else None
        assert hit and hit[0]==expected,(expected,hit)
        measurements.append((time.perf_counter()-start)*1000)
    print(platform.machine(),expected,'p50/p95 ms after decode',np.percentile(measurements[1:],[50,95]).round(1),flush=True)
"""


def main():
    url=subprocess.check_output(['docker','context','inspect','--format',
                                 '{{.Endpoints.docker.Host}}'],text=True).strip()
    if not url.startswith('unix://') or os.environ.get('DOCKER_HOST'):
        raise RuntimeError('Use a local Docker daemon')
    images={label:base64.b64encode(Path('private/samples',name+'.png').read_bytes()).decode()
            for label,name in [('start','title-live'),('dungeon','home-normal'),
                               ('grassland','quest-start')]}
    for arch,tag in [('amd64','check'),('arm64','arm64')]:
        subprocess.run(['docker','run','--rm','-i','--network=none','--platform','linux/'+arch,
                        '--read-only','--cap-drop=ALL','--mount',
                        'type=bind,source='+str(Path('private/pve').resolve())+',target=/route,readonly',
                        '--entrypoint','python','drapo-local:'+tag,'-c',PROBE],
                       input=json.dumps(images),text=True,check=True,timeout=150)


if __name__=='__main__':
    main()
