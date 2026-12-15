"""Provision the first persistent test phone once. This uses prepaid Clousd minutes."""
import json
from pathlib import Path
import signal
import statistics
import time
import os

from drapo.device import Clousd, PACKAGE, api_key

LABEL = 'Dragon Poker - PvE 01'
RECORD = Path('private/probe.json')
PLAY = 'com.android.vending'


def check(api):
    if api.devices() or RECORD.exists():
        raise RuntimeError('Already provisioned or account not empty. Refusing to duplicate.')
    bal = api.call('GET','/balance')
    if (bal['balance_cents'] < 10 or bal.get('warnings') or
            bal['pay_as_you_go']['per_minute'] != '$0.004' or
            bal['prices']['gb']['residential'] != '$2.50'):
        raise RuntimeError('Check available balance, prices and warnings')
    net = api.call('GET','/network/options')
    print('Available types', net['types'],flush=True)
    if not any(c['code'] == 'JP' for c in net['countries']) or 'residential' not in net['types']:
        raise RuntimeError('Default network unavailable')
    return bal['balance_cents']


def inspect(phone, report):
    start = time.monotonic()
    deadline = start + 180
    while time.monotonic() < deadline:
        state = phone.state()
        if state == 'running':
            break
        if state not in ('starting', 'stopped'):
            raise RuntimeError('Startup error')
        time.sleep(4)
    else:
        raise RuntimeError('Boot timed out')
    report['ready_s'] = round(time.monotonic() - start, 1)
    print('ready',report['ready_s'],flush=True)
    pkgs = phone.call('POST', phone.path + '/action', {'op':'installed'}).get('packages',[])
    report['installed'] = {name:name in pkgs for name in (PLAY,PACKAGE,'com.google.android.gms')}
    print('package presence', report['installed'],flush=True)
    durations=[]
    for _ in range(6):
        if time.monotonic() > deadline:
            return
        time.sleep(.56)
        tick = time.monotonic()
        frame = phone.observe()
        durations.append(round(1000*(time.monotonic()-tick)))
        report['screen'] = [frame.width,frame.height]
        report['image'] = list(frame.image.shape[:2][::-1])
    report['observe_ms'] = durations
    report['median_ms'] = statistics.median(durations)
    print('capture times (ms)',durations,flush=True)
    if PLAY in pkgs and time.monotonic() < deadline:
        phone.call('POST',phone.path+'/action',dict(op='intent',intent=dict(
                action='android.intent.action.VIEW',package=PLAY,
                data='market://details?id='+PACKAGE)))
        time.sleep(3)
        data = phone.call('GET',phone.path+'/observe?w=540&ui=1')
        report['opened_play'] = data.get('package') == PLAY
        # Save only boolean app-store checks. Never persist screenshots or account text.
        labels = set(x.get('text','').strip().lower() for x in data.get('ui',[]) if not x.get('password'))
        report['sign_in'] = bool({'sign in','log in','登入','登录','ログイン'} & labels)
        report['install_button'] = bool({'install','安裝','安装','インストール'} & labels)
        report['title'] = any('ドラゴンポーカー' in x for x in labels)


def main():
    os.umask(0o077)
    k = api_key()
    api = Clousd(k)
    start = check(api)
    body = dict(kind='cloud',android='14',label=LABEL,region='JP',burner=False,
                network={'type':'residential','country':'JP'},idempotency_key='drapo-pve01-jp-default-14')
    try:
        response = api.call('POST','/devices',body)
    except (OSError, KeyError, ValueError):
        # Recover an ambiguous creation by label before leaving any device on.
        time.sleep(4)
        ours = [d for d in api.devices() if d.get('label') == LABEL]
        if len(ours) != 1:
            raise
        response = ours[0]
    name = response['name']
    phone = Clousd(k, name)
    report = dict(name=name, android=response.get('android'), start_cents=start)
    try:
        print('test phone:', name, flush=True)
        RECORD.parent.mkdir(mode=0o700, exist_ok=True)
        RECORD.write_text(json.dumps(report))
        inspect(phone, report)
    finally:
        phone.stop_owned()
        report['stopped'] = True
        print('stop confirmed',flush=True)
        report['balance_cents'] = api.call('GET','/balance')['balance_cents']
        RECORD.write_text(json.dumps(report, indent=2))
        print(report)


if __name__ == '__main__':
    def on_exit(_signum, _frame):
        raise SystemExit(1)
    signal.signal(signal.SIGTERM, on_exit)
    main()
