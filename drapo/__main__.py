import argparse
from copy import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from getpass import getpass
import os
from pathlib import Path
import signal
import sys
from threading import Event
import tempfile

import cv2 as cv

from .device import Adb, Clousd, KEYFILE, api_key
from .policy import parse, decide, warm_policy
from .route import teach, known_route
from .runtime import run, replay, event


def connect():
    key = getpass('貼上 Clousd API key，輸入會隱藏 > ').strip()
    if not key.startswith('cl_live_'):
        raise ValueError('Expected a Clousd API key')
    phones = Clousd(key).devices()
    KEYFILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=KEYFILE.parent, delete=False, mode='w') as f:
        f.write(key)
    os.replace(f.name, KEYFILE)
    print('連線成功，沒有啟動手機。')
    for phone in phones:
        print(phone['name'], phone.get('label',''), phone['state'])


def main():
    parser = argparse.ArgumentParser(prog='drapo')
    cmds = parser.add_subparsers(dest='cmd',required=True)
    for name in ('connect','devices'):
        cmds.add_parser(name)
    plan = cmds.add_parser('plan')
    plan.add_argument('field')
    plan.add_argument('hand')
    simulation = cmds.add_parser('replay')
    simulation.add_argument('path', type=Path)
    simulation.add_argument('--skills',action='store_true',help='Preview detected skill badges and the turn timer.')
    label = cmds.add_parser('teach')
    label.add_argument('image')
    label.add_argument('name')
    for dest in ('--heading','--button'):
        label.add_argument(dest, type=int, nargs=4, required=True, metavar=('X','Y','W','H'))
    session = cmds.add_parser('run')
    for p in (session, plan, simulation):
        p.add_argument('--team',choices=['mixed','cpu','human'],default='mixed')
    device = session.add_mutually_exclusive_group(required=True)
    device.add_argument('--phone',nargs='+',help='Clousd device names')
    device.add_argument('--adb',nargs='+',help='ADB serial numbers')
    session.add_argument('--stream',action='store_true',help='Receive fresh Clousd frames over WebRTC.')
    session.add_argument('--manage',action='store_true',help='Start and stop idle Clousd devices. Uses billable minutes.')
    session.add_argument('--execute',action='store_true',help='Send actions. Default is observe only.')
    session.add_argument('--launch',action='store_true',help='Open installed game. Requires --execute.')
    session.add_argument('--seconds',type=int,default=120)
    session.add_argument('--limit',type=int,default=30)
    session.add_argument('--idle',type=int,default=100)
    session.add_argument('--runs',type=int,default=1,help='Normal-dungeon results per device (1–20).')
    session.add_argument('--route',type=Path,default=Path('private/route'))
    session.add_argument('--grassland',action='store_true',
                         help='Require complete local profiles and verify the requested number of results.')
    session.add_argument('--sp',choices=('off','absolute','both'),default='off',
                         help='Use the verified CPU-only SP layout on a managed grassland run.')
    a = parser.parse_args()
    if a.cmd == 'connect':
        connect()
    elif a.cmd == 'devices':
        for d in Clousd(api_key()).devices():
            event(name=d['name'],state=d['state'])
    elif a.cmd == 'plan':
        event(choices=decide(parse(a.field),parse(a.hand),a.team))
    elif a.cmd == 'replay':
        replay(a.path,a.team,skills=a.skills)
    elif a.cmd == 'teach':
        if Path(a.name).name != a.name:
            parser.error('Use a simple label')
        img = cv.imread(a.image)
        if img is None:
            parser.error('Invalid screenshot')
        teach(img, [a.heading, a.button],Path('private/route')/(a.name+'.npz'))
    elif a.cmd == 'run':
        names = a.phone or a.adb
        if len(names) > 4 or len(names) != len(set(names)) or not all(names):
            parser.error('Choose 1 to 4 unique devices')
        if a.stream and not a.phone:
            parser.error('WebRTC requires a Clousd phone')
        if a.stream:
            import asyncio
            try:
                import aiortc
                from .stream import run_live
            except ImportError:
                parser.error('Install requirements-stream.txt before using --stream')
        if a.launch and not a.execute or a.adb and a.manage:
            parser.error('Launch requires execute. Power management is for Clousd only.')
        if not (1 <= a.seconds <= 14400 and 1 <= a.limit <= 2500 and 1 <= a.idle <= 300
                and 1 <= a.runs <= 20):
            parser.error('Invalid runtime limits')
        profiles={}
        if a.sp!='off' and not (a.grassland and a.launch and a.manage):
            parser.error('SP use requires --grassland --launch --manage')
        if a.grassland:
            if not (a.stream and a.execute):
                parser.error('Grassland farming requires --stream and --execute')
            if len(names)>1 and '{phone}' not in str(a.route):
                parser.error('Use --route with a {phone} placeholder for separate profiles')
            profiles={name:known_route(a.route,name) for name in names}
        stop = Event()
        for sig in (signal.SIGTERM,signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        def worker(name):
            try:
                options=copy(a)
                if a.grassland:
                    options.calibrated=profiles[name]
                lease = Clousd(api_key(),name).lease(a.manage) if a.phone else nullcontext(Adb(name))
                with lease as phone:
                    if a.stream:
                        completed=asyncio.run(run_live(phone,options,stop))
                        if a.grassland and completed!=a.runs:
                            event(device=name,stopped='incomplete',completed=completed,expected=a.runs)
                            return False
                    else:
                        run(phone,options,stop)
            except Exception as err:
                event(device=name,error=str(err))
                return False
            return True
        warm_policy(a.team)
        if a.grassland:
            warm_policy('cpu')
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            results = list(pool.map(worker,names))
        return 0 if all(results) else 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, OSError) as e:
        print(str(e),file=sys.stderr)
        sys.exit(1)
