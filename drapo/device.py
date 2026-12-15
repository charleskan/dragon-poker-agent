"""Transport adapters. Cloud creation is separate from power and game inputs."""
from contextlib import contextmanager
from dataclasses import dataclass
import base64
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.parse import quote

import cv2 as cv
import numpy as np
import requests

PACKAGE = 'jp.co.asobism.drapoker'
KEYFILE = Path(__file__).resolve().parents[1] / 'private' / 'clousd.key'


def api_key():
    key = os.getenv('CLOUSD_API_KEY')
    if not key and KEYFILE.is_file():
        if KEYFILE.stat().st_mode & 0o077:
            raise RuntimeError('Private key file must be mode 600')
        key = KEYFILE.read_text().strip()
    if not key:
        raise RuntimeError('Clousd login required. Run Connect.command locally.')
    return key


@dataclass
class Frame:
    image: np.ndarray
    package: str
    width: int
    height: int
    seq: int | None = None
    captured: float | None = None
    received: float | None = None


def decode(data):
    image = cv.imdecode(np.frombuffer(data, dtype=np.uint8), cv.IMREAD_COLOR)
    if image is None:
        raise ValueError('Unreadable frame')
    return image


class SourceAddressMismatch(RuntimeError):
    def __init__(self, address):
        self.address=address
        super().__init__('Clousd observed a different caller IP')


class StartRejected(RuntimeError):
    """The server declined this start, so the caller owns no power lease."""


class CreationRefused(RuntimeError):
    """An explicit refusal, distinct from a lost response to a paid request."""
    def __init__(self, status):
        self.status = status
        super().__init__(f'Clousd refused creation (HTTP {status})')


class TemporaryReadError(RuntimeError):
    """A retryable server failure on a read, never on an input or power command."""


class DeviceNotListed(RuntimeError):
    """Device details can transiently disappear while a known job restores storage."""


class Clousd:
    def __init__(self, key, name=''):
        self.http = requests.Session()
        self.http.headers.update({'Authorization': 'Bearer ' + key, 'Cache-Control': 'no-cache'})
        self.name = name
        self.path = '/devices/' + quote(name, safe='')
        self.next_request = 0.
        self.power_notice = None
        self.start_handle = None

    def call(self, method, path, payload=None):
        # Spend one token immediately on an action after a successful observation,
        # repay the interval before the next read. At 0.55 s per token even a
        # continuous session with a one-request burst stays below 120/minute.
        if path.startswith('/devices/'):
            now = time.monotonic()
            if path.endswith(('/action', '/act')):
                if self.next_request - now > .551:
                    raise RuntimeError('Action burst refused')
            else:
                time.sleep(max(0., self.next_request - now))
            self.next_request = max(self.next_request, time.monotonic()) + .55
        # Device state can remain cached after a completed job. Vary read URLs.
        params = {'_ts': str(time.time_ns() // 1000000)} if method == 'GET' else None
        power_change=method=='POST' and path in (self.path+'/start',self.path+'/stop')
        creating = method == 'POST' and path == '/devices'
        # The installed-package query is read-only even though the provider
        # serves it through POST. Never retry a gesture, intent or power change.
        package_list = method=='POST' and path==self.path+'/action' and payload=={'op':'installed'}
        screen_read = method=='GET' and path in (self.path+'/observe?w=720&ui=0',
                                                 self.path+'/observe?w=160&ui=1')
        extra = {}
        if creating:
            if not isinstance(payload,dict) or not payload.get('idempotency_key'):
                raise ValueError('Missing Clousd creation key')
            extra['headers'] = {'Idempotency-Key':payload['idempotency_key']}
        for attempt in range(2):
            try:
                res = self.http.request(method, 'https://api.clousd.com/v1' + path, params=params,
                                        json=payload, timeout=(6, 35 if power_change or creating else 15),
                                        allow_redirects=False, **extra)
                # A freshly started phone can briefly reject its first screen
                # request. Only repeat the read, never an input or power job.
                if not attempt and (screen_read or package_list) and res.status_code in (409,502,503,504):
                    time.sleep(2)
                    if screen_read:
                        params={'_ts':str(time.time_ns()//1000000)}
                    continue
                break
            except (requests.Timeout,requests.ConnectionError,requests.exceptions.ChunkedEncodingError):
                # A read can be repeated. Do not replay gestures or power operations.
                read_only = method=='GET' or package_list or (
                    method=='POST' and path==self.path+'/action' and
                    payload==dict(op='app_info',package=PACKAGE))
                if not read_only or attempt:
                    raise
                time.sleep(.75)
                if method=='GET':
                    params={'_ts':str(time.time_ns()//1000000)}
        if creating and res.status_code in (400,401,402,403,404,422,429):
            raise CreationRefused(res.status_code)
        if (method=='POST' and path==self.path+'/start'
                and res.status_code in (400,401,402,403,404,409,429)):
            if res.status_code==402:
                raise StartRejected('Payment required. No top-up attempted.')
            raise StartRejected(f'Clousd refused this start (HTTP {res.status_code}). No phone taken over.')
        if path == self.path+'/act' and res.status_code == 409:
            raise RuntimeError('Clousd screen changed or is busy. Action cancelled.')
        if res.status_code == 402:
            raise RuntimeError('Payment required. No top-up attempted.')
        if res.status_code == 429:
            raise RuntimeError('Cloud rate limit. Stop this session.')
        if method=='GET' and path==self.path and res.status_code==404:
            raise DeviceNotListed('Clousd HTTP 404 on device status')
        if method == 'GET' and 500 <= res.status_code < 600:
            raise TemporaryReadError('Cloud read unavailable')
        if res.status_code not in (200, 201, 202):
            info = ''
            if (path == '/devices' or path.endswith(('/op','/adb'))) and res.status_code in (400, 403, 409):
                try:
                    error = res.json()
                    if path == self.path + '/op' and res.status_code == 403 and error.get('error') == 'forbidden':
                        peer = re.fullmatch(r"your address ([0-9.]+) is not in the device's allow_ips[.]?", str(error.get('message','')).strip())
                        if peer:
                            raise SourceAddressMismatch(peer[1])
                    info = ' ' + str(error.get('error',''))[:50] + ' ' + str(error.get('message',''))[:180]
                    info = re.sub(r'cl_live_\S+', '[hidden]', info)
                    info = re.sub(r'\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b','[IP]',info)
                except ValueError:
                    pass
            raise RuntimeError(f'Clousd HTTP {res.status_code} on {path}' + info)
        data = res.json()
        if not isinstance(data,dict) or data.get('ok') is False or data.get('error'):
            raise RuntimeError('Clousd operation failed on ' + path)
        return data

    def devices(self):
        return self.call('GET', '/devices')['devices']

    def create_jp_phone(self, label, key):
        """Create a persistent, metered cloud phone. Clousd starts it on creation."""
        if not re.fullmatch(r'[a-f0-9]{32}',key) or not re.fullmatch(r'Drapo JP [a-f0-9]{16}',label):
            raise ValueError('Invalid cloud reservation')
        return self.call('POST','/devices',dict(
            kind='cloud', android='14', label=label, region='JP', burner=False,
            network={'type':'residential','country':'JP'}, idempotency_key='drapo-'+key))

    def state(self):
        device = self.call('GET', self.path)['device']
        if device.get('kind', 'cloud') != 'cloud' or device['name'] != self.name:
            raise RuntimeError("Unexpected device")
        return device['state']

    def _starting_state(self):
        # Only an accepted start with a job handle allows a transient missing
        # detail page. Never use this for identity, gameplay, attach or shutdown.
        try:
            return self.state()
        except DeviceNotListed:
            if not self.start_handle:
                raise
            if self.power_notice:
                self.power_notice('restoring')
            return 'starting'

    def power(self, op):
        assert op in ('start', 'stop')
        if op=='start':
            self.start_handle=None
        job = self.call('POST', self.path + '/' + op)['job']
        # Keep the original handle even when later polls omit the id.
        path = '/jobs/' + quote(str(job['id']),safe='') if job.get('id') is not None else None
        if op=='start':
            self.start_handle=path
        end = time.monotonic() + (300 if op=='start' else 150)
        checks = failures = 0
        while path and job['state'] == 'running' and time.monotonic() < end:
            time.sleep(5)
            checks += 1
            try:
                updated = self.call('GET',path)['job']
                if 'state' not in updated:
                    raise TemporaryReadError('Incomplete power status')
                job = updated
                if op=='start' and job['state']=='running' and checks%5==0:
                    # Some jobs lag the actual state. Check both API views.
                    if self._starting_state()=='running' and any(
                            row.get('name')==self.name and row.get('state')=='running'
                            for row in self.devices()):
                        return
                    if self.power_notice:
                        self.power_notice('waiting')
            except (requests.RequestException,TemporaryReadError,ValueError,KeyError):
                failures+=1
                if failures>=4:
                    raise
                if self.power_notice:
                    self.power_notice('retry_read')
                continue
            failures=0
        if job['state'] != 'done':
            raise RuntimeError('Power operation not confirmed: ' + op)

    def stop_owned(self,*,unsettled=False):
        # Only for a phone this session started. An unresponsive state endpoint
        # must not prevent the stop command. Verify both endpoints after a delay.
        errors = (RuntimeError, requests.RequestException, KeyError, ValueError)
        until=time.monotonic()+300
        def status():
            try:
                return self.state()
            except errors:
                return None
        def starting():
            # A lost HTTP response can leave an accepted provisioning job.
            # This endpoint may be unavailable to a scoped device key.
            try:
                return any(j.get('phone')==self.name and j.get('kind') in ('start','create')
                           and j.get('state')=='running' for j in self.call('GET','/jobs')['jobs'])
            except errors:
                return False
        for delay in (0, 3, 6, 10):
            time.sleep(delay)
            state=status()
            # Clousd can mark a stop job done during startup, then finish
            # powering on. Do not spend all shutdown attempts in that state.
            while (state in ('starting','creating') or
                   unsettled and state in ('stopped',None) and starting()) and time.monotonic()<until:
                time.sleep(5)
                state=status()
            if state!='stopped':
                try:
                    self.power('stop')
                except errors:
                    pass
            try:
                time.sleep(2)
                if self.state() == 'stopped':
                    time.sleep(2)
                    if any(d['name'] == self.name and d['state'] == 'stopped'
                           for d in self.devices()):
                        if unsettled:
                            # Allow the inventory to catch up to a late start.
                            time.sleep(6)
                            if status()!='stopped' or starting():
                                continue
                        return
            except errors:
                pass
        raise RuntimeError('STOP NOT CONFIRMED. Check the phone in the Clousd dashboard NOW.')

    @contextmanager
    def lease(self, manage):
        if not manage:
            if self.state() != 'running':
                raise RuntimeError('Attach mode only observes an already running phone')
            yield self
            return
        monotonic,wall=time.monotonic(),time.time()
        if self.state() != 'stopped':
            raise RuntimeError('Managed mode requires an idle stopped phone')
        def interrupted():
            return abs((time.time()-wall)-(time.monotonic()-monotonic))>4
        if interrupted():
            raise RuntimeError('Clock changed before starting the phone')
        must_stop=True
        settled=False
        try:
            try:
                self.power('start')
            except StartRejected:
                # A racing operator may now be running the phone. A lost
                # response is different: in that case still run cleanup.
                must_stop=False
                raise
            state=self._starting_state()
            # Provisioning can lag a completed start job. Allow time for the
            # device to transition, without ever resubmitting the start.
            for attempt in range(12):
                if state not in ('starting','creating') or interrupted():
                    break
                if self.power_notice and attempt%5==0:
                    self.power_notice('waiting')
                time.sleep(5)
                state=self._starting_state()
            if state != 'running':
                raise RuntimeError('Phone is not running')
            settled=True
            # A host can sleep between accepting the start job and the first
            # usable frame. Finish checking ownership, then immediately stop.
            if interrupted():
                raise RuntimeError('Clock changed while starting the phone')
            yield self
        finally:
            if must_stop:
                if not settled and self.power_notice:
                    try:
                        self.power_notice('closing')
                    except Exception:
                        pass  # diagnostics must never prevent power-down
                self.stop_owned(unsettled=not settled)
                self.start_handle=None

    def observe(self):
        data = self.call('GET', self.path + '/observe?w=720&ui=0')
        screen = data['screen']
        return Frame(decode(base64.b64decode(data['image']['data'], validate=True)),
                     data.get('package', ''), int(screen['w']), int(screen['h']), data.get('seq'))

    def act(self, action, *, frame=None):
        if action['op'] == 'open_app' and action.get('package') == PACKAGE:
            self.call('POST', self.path + '/action', dict(op='open_app', package=PACKAGE))
            return
        if action['op'] not in ('swipe', 'tap'):
            raise ValueError('Unsupported action')
        if frame is None or frame.package != PACKAGE or type(frame.seq) is not int or frame.seq < 0:
            raise RuntimeError('Missing current Dragon Poker observation')
        # Never retry input if another observer or action superseded this frame.
        payload = dict(action, seq=frame.seq, settle=False)
        return self.call('POST', self.path + '/act', payload)


class Adb:
    def __init__(self, serial):
        self.name = serial
        self.bin = shutil.which('adb') or str(Path.home()/'Library/Android/sdk/platform-tools/adb')

    def cmd(self, *args):
        return subprocess.run([self.bin, '-s', self.name, *map(str, args)],
                              check=True, stdout=subprocess.PIPE, timeout=5).stdout

    def foreground(self):
        window = self.cmd('shell', 'dumpsys', 'window', 'windows').decode(errors='replace')
        m = re.search(r'mCurrentFocus=[^\n]*?\s([\w.]+)/', window)
        return m[1] if m else ''

    def observe(self):
        image = decode(self.cmd('exec-out', 'screencap', '-p'))
        h, w = image.shape[:2]
        return Frame(image, self.foreground(), w, h)

    def act(self, a):
        if a['op'] == 'open_app' and a['package'] == PACKAGE:
            self.cmd('shell', 'monkey', '-p', PACKAGE, '-c', 'android.intent.category.LAUNCHER', 1)
        elif self.foreground() != PACKAGE:
            raise RuntimeError('App changed')
        elif a['op'] == 'swipe':
            self.cmd('shell', 'input', 'swipe', a['x'], a['y'], a['x2'], a['y2'], a['ms'])
        elif a['op'] == 'tap':
            self.cmd('shell', 'input', 'tap', a['x'], a['y'])
        else:
            raise ValueError('Unsupported action')
