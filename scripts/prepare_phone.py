"""Install the verified split release on the already provisioned phone and run a short smoke test."""
import argparse
import base64
import secrets
from contextlib import contextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import statistics
import subprocess
import shutil
import time

import cv2 as cv
import requests

from drapo.device import PACKAGE, Clousd, api_key, SourceAddressMismatch
from drapo.vision import Reader

ROOT = Path('private')
HASHES = {'jp.co.asobism.drapoker.apk':'6f1f6c23430e77507f9866b7043d5d991732d5e64abda12c714efca43bed152c',
          'config.arm64_v8a.apk':'1e1a514c5dd2047f014ac80f3b309d59d76c6ea258f3b4d4c6dc247b2add80b7'}
CERT = 'a352a0f442a95f0d88250a305704685d1707157c335b5685fba78f752ce69da5'
STAMP = '3257d599a49d2c961a471ca9843f59d341a405884583fc087df4237b733bbd6d'


def verify():
    sdk = Path.home()/'Library/Android/sdk/build-tools/33.0.0'
    env = dict(os.environ, JAVA_HOME='/Applications/Android Studio.app/Contents/jre/Contents/Home')
    parts = []
    for name, digest in HASHES.items():
        path = ROOT/'package'/name
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise RuntimeError('Unexpected APK hash')
        signed = subprocess.check_output([sdk/'apksigner','verify','--verbose','--print-certs',path],
                                         text=True, env=env)
        if any(line not in signed.splitlines() for line in (
                'Signer #1 certificate SHA-256 digest: '+CERT,
                'Source Stamp Signer certificate SHA-256 digest: '+STAMP,
                'Verified for SourceStamp: true','Number of signers: 1')):
            raise RuntimeError('Certificate mismatch')
        info = subprocess.check_output([sdk/'aapt','dump','badging',path],text=True)
        if f"package: name='{PACKAGE}' versionCode='224'" not in info:
            raise RuntimeError('Package mismatch')
        parts.append(path)
    print('Two signed APKs verified',flush=True)
    return parts


def public_ip():
    ip = ipaddress.ip_address(requests.get('https://checkip.amazonaws.com/',timeout=10).text.strip())
    if not ip.is_global or ip.version != 4:
        raise RuntimeError('Need one public IPv4')
    return str(ip)


@contextmanager
def temporary_relay(phone,ip):
    path = phone.path + '/adb'
    initial = phone.call('GET',path)
    if initial.get('adb',initial).get('enabled'):
        raise RuntimeError('Refusing to replace existing ADB relay')
    try:
        relay=phone.call('POST',path,dict(ttl_hours=1,allow_ips=[ip+'/32']))
        for delay in (3,5,8):
            time.sleep(delay)
            status=phone.call('GET',path)
            cfg=status.get('adb',status)
            if cfg.get('enabled'):
                if cfg.get('allow_ips') not in ([ip],[ip+'/32']):
                    raise RuntimeError('Unexpected IP scope')
                print('Relay confirmed and scoped to this source IP',flush=True)
                break
        else:
            raise RuntimeError('ADB activation not confirmed')
        yield relay
    finally:
        phone.call('DELETE',path)
        print('Temporary ADB relay closed',flush=True)


def android(phone, *cmd):
    data=phone.call('POST', phone.path+'/op',
                    {'op':'shell','args':{'argv':list(cmd),'timeout':12}})['data']
    out=base64.b64decode(data.get('out_b64','')).decode(errors='replace').strip()
    if data.get('rc') != 0 or out.startswith('Failure'):
        err=base64.b64decode(data.get('err_b64','')).decode(errors='replace')
        raise RuntimeError('Package setup failed: '+(err or out)[:220])
    return out


def upload(phone, src, dest):
    with src.open('rb') as f:
        r=phone.http.put('https://api.clousd.com/v1'+phone.path+'/files',
                         params={'path':dest},data=f,headers={'Content-Type':'application/octet-stream'},
                         timeout=(15,100),allow_redirects=False)
    if r.status_code!=200:
        raise RuntimeError('File transfer returned HTTP '+str(r.status_code))
    info=r.json()['data']
    if info.get('rc',0)!=0 or int(info['bytes'])!=src.stat().st_size:
        raise RuntimeError('Incomplete file transfer')
    if android(phone,'sha256sum',dest).split()[0] != HASHES[src.name]:
        raise RuntimeError('Remote APK integrity check failed')
    print('Verified upload',src.name,flush=True)


def install(phone,ip,parts):
    try:
        transfer(phone,ip,parts)
    except SourceAddressMismatch as mismatch:
        # Trusted Clousd API identified the peer for our own authenticated session.
        # Only use the one peer address and never expand to a network.
        peer=ipaddress.IPv4Address(mismatch.address)
        if peer.is_loopback or peer.is_unspecified or peer.is_multicast or peer.is_link_local or str(peer)==ip:
            print('Peer address unusable for public relay',flush=True)
            raise
        print('Use the single source address reported for this connection by Clousd',flush=True)
        time.sleep(2)
        transfer(phone,str(peer),parts)


def native_install(relay,parts):
    # Standard authenticated ADB on the same short-lived relay.
    cfg=relay.get('adb',relay)
    host,port=cfg['host'],int(cfg['port'])
    code=relay.get('code',cfg.get('code',''))
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]+',host) or not 1024<=port<=65535:
        raise RuntimeError('Invalid host address')
    if not re.fullmatch(r'[A-Za-z0-9_-]{4,100}',code):
        raise RuntimeError('Invalid relay login format')
    serial=f'{host}:{port}'
    binary=shutil.which('adb') or str(Path.home()/'Library/Android/sdk/platform-tools/adb')
    def command(*args,timeout=18):
        try:
            result=subprocess.run([binary,*args],text=True,capture_output=True,timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError('ADB operation timed out') from None
        # ADB may print its status on stderr. Never log the one-time code.
        detail = (result.stdout+' '+result.stderr).replace(code,'[private]').strip()
        return result.returncode, detail
    try:
        for delay in (0,6):
            time.sleep(delay)
            rc,msg=command('connect',serial)
            if not rc and re.search(r'(?:already )?connected to ',msg):
                break
        else:
            issue=next((reason for reason in ('refused','timed out','unreachable','not resolve','reset') if reason in msg.lower()),'transport')
            raise RuntimeError('Native ADB connection failed: '+issue)
        rc,msg=command('-s',serial,'wait-for-device',timeout=22)
        if rc:
            raise RuntimeError('ADB connection not ready')
        rc,msg=command('-s',serial,'shell','clousd-login',code)
        if rc or re.search('unauthori|failed|denied|invalid|wrong|expired|error:|offline',msg,re.I):
            reason=next((k for k in ('offline','unauthorized','failed','denied','invalid','expired','not found','closed','timeout') if k in msg.lower()),'status error')
            raise RuntimeError(f'Clousd login did not complete ({rc}, {reason})')
        # Zero exit may have no message. A successful, authorized device query confirms access.
        rc,msg=command('-s',serial,'shell','getprop','ro.product.cpu.abilist')
        if rc or 'arm64-v8a' not in msg:
            raise RuntimeError('ARM64 compatibility not confirmed after relay login')
        print('Installing by authenticated ADB',flush=True)
        rc,msg=command('-s',serial,'install-multiple',*parts,timeout=170)
        if rc or 'Success' not in msg:
            result=re.search(r'INSTALL_[A-Z_]+',msg)
            raise RuntimeError('Native split install failed: '+(result[0] if result else 'transfer or package error'))
        rc,msg=command('-s',serial,'shell','pm','path',PACKAGE)
        if rc or 'base.apk' not in msg or 'arm64' not in msg:
            raise RuntimeError('Package Manager did not confirm both components')
        print('Package Manager confirmed both splits',flush=True)
    finally:
        command('disconnect',serial)


def transfer(phone,ip,parts):
    # Use Clousd HTTPS file transfer plus the Android package manager for split APKs.
    with temporary_relay(phone, ip) as relay:
        try:
            abis=android(phone,'getprop','ro.product.cpu.abilist')
        except SourceAddressMismatch as err:
            if err.address != ip:
                raise
            print('HTTPS did not accept the confirmed current IP. Testing authenticated relay.',flush=True)
            return native_install(relay,parts)
        except RuntimeError as err:
            if 'enable ADB access' not in str(err):
                raise
            time.sleep(6)
            abis=android(phone,'getprop','ro.product.cpu.abilist')
        if 'arm64-v8a' not in abis:
            raise RuntimeError('ARM64 unavailable')
        print('Phone supports ARM64, preparing APKs',flush=True)
        tmp='/data/local/tmp/drapo-'+secrets.token_hex(8)
        dests=[]
        session=None
        try:
            for i,src in enumerate(parts):
                dest=tmp+'-'+str(i)+'.apk'
                dests.append(dest)
                upload(phone,src,dest)
            total=str(sum(src.stat().st_size for src in parts))
            info=android(phone,'pm','install-create','-S',total)
            match=re.search(r'\[(\d+)\]',info)
            if not match:
                raise RuntimeError('Android install session not created')
            session=match[1]
            for src,dest,label in zip(parts,dests,['base.apk','config.arm64_v8a.apk'],strict=True):
                android(phone,'pm','install-write','-S',str(src.stat().st_size),session,label,dest)
            if 'Success' not in android(phone,'pm','install-commit',session):
                raise RuntimeError('Package install not confirmed')
            session=None
            paths=android(phone,'pm','path',PACKAGE)
            if 'base.apk' not in paths or 'arm64' not in paths:
                raise RuntimeError('Missing split')
            print('Package Manager confirmed both APKs', flush=True)
        finally:
            if session:
                try:
                    android(phone,'pm','install-abandon',session)
                except Exception:
                    print('Could not release package install session')
            for dst in dests:
                try:
                    android(phone,'rm','-f',dst)
                except Exception:
                    print('Temporary APK cleanup could not be confirmed')


def smoke(phone):
    phone.act(dict(op='open_app',package=PACKAGE))
    start=time.monotonic()
    latency=[]
    previous=-5
    reader=Reader()
    while time.monotonic()-start<24:
        time.sleep(.65)
        t=time.monotonic()
        frame=phone.observe()
        elapsed=time.monotonic()-start
        if frame.package != PACKAGE:
            print('Waiting for game foreground',round(elapsed,1),flush=True)
            continue
        latency.append(round(1000*(time.monotonic()-t)))
        if elapsed-previous>=4:
            previous=elapsed
            path=ROOT/f'boot-{len(latency):02d}.png'
            cv.imwrite(str(path),frame.image)
            print('Foreground confirmed',frame.width,frame.height,path,flush=True)
        if reader.read(frame.image) is not None:
            break
    if not latency:
        raise RuntimeError('Game did not stay in foreground')
    print('observe_ms n, median, max:',len(latency),statistics.median(latency),max(latency),flush=True)


def main():
    os.umask(0o077)
    arg = argparse.ArgumentParser()
    arg.add_argument('--apply',action='store_true')
    arg.add_argument('--native',action='store_true')
    args = arg.parse_args()
    parts=verify()
    if not args.apply:
        return
    record = json.loads((ROOT/'probe.json').read_text())
    phone = Clousd(api_key(),record['name'])
    d = phone.call('GET',phone.path)['device']
    if d.get('label') != 'Dragon Poker - PvE 01' or d['state']!='stopped':
        raise RuntimeError('Unexpected phone or state')
    funds = phone.call('GET','/balance')
    warnings=[msg for msg in funds.get('warnings',[]) if not msg.startswith('Traffic beyond the plan used ')]
    if funds['balance_cents'] < 50 or warnings:
        raise RuntimeError('Review balance')
    ip = public_ip()
    try:
        print('Starting the existing phone',flush=True)
        with phone.lease(True):
            print('Phone started',flush=True)
            time.sleep(4)
            packages=phone.call('POST',phone.path+'/action',dict(op='installed'))['packages']
            if PACKAGE not in packages:
                if args.native:
                    with temporary_relay(phone,ip) as relay:
                        time.sleep(5)
                        native_install(relay,parts)
                else:
                    install(phone,ip,parts)
            smoke(phone)
    finally:
        print('Final state:',phone.state(),flush=True)
        b=phone.call('GET','/balance')
        print('Balance, running:',b['balance'],len(b['running_per_minute']),flush=True)


if __name__=='__main__':
    def cancel(*_):
        raise SystemExit(1)
    signal.signal(signal.SIGTERM,cancel)
    main()
