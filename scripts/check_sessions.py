"""Exercise the real HTTP adapter against deterministic offline responses and screenshots."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

from drapo.device import Clousd, PACKAGE
from drapo.runtime import run

root = Path(sys.argv[1])
images = {n: base64.b64encode((root / f'pve-sample-{n}.png').read_bytes()).decode()
          for n in (1,3,4)}


def exercise(i):
    client = Clousd('offline-test', f'test-{i}')
    actions = []
    frames = enumerate([3,3,3,1,1,4,4],start=1)
    stop = threading.Event()
    class OfflineHTTP:
        def request(self, method, url, **kwargs):
            assert url.startswith(f'https://api.clousd.com/v1/devices/test-{i}/')
            if method == 'GET':
                assert url.endswith('/observe?w=720&ui=0')
                seq,frame=next(frames)
                data = dict(package=PACKAGE, seq=seq, screen=dict(w=640,h=1136),
                            image=dict(data=images[frame]))
            else:
                assert method == 'POST' and url.endswith('/act')
                actions.append(kwargs['json'])
                data = {'ok':True}
            return SimpleNamespace(status_code=200, json=lambda:data)
    client.http = OfflineHTTP()
    args = SimpleNamespace(route='tests/none',launch=False,execute=True,team='mixed',
                           seconds=20,limit=2,idle=10)
    run(client,args,stop)
    assert [a['seq'] for a in actions] == [2,7]
    assert all(a['settle'] is False for a in actions)
    assert [a['x'] for a in actions] == [244,396], actions
    assert all(a['op']=='swipe' and a['y']>a['y2'] for a in actions)
    return len(actions)


with redirect_stdout(StringIO()) as output, ThreadPoolExecutor(4) as pool:
    results = list(pool.map(exercise, range(4)))
print(output.getvalue())
print('Only mock HTTP, four independent sessions, swipes:',results)
