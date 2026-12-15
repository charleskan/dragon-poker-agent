"""A time-bounded manual login on the user's cloud phone. No observations or input recording."""
import argparse
import json
from pathlib import Path
import signal
import sys
import select
import time
import webbrowser

from drapo.device import Clousd, PACKAGE, api_key

DASHBOARD='https://clousd.com/app/devices.php'
PLAY='com.android.vending'
LABEL='Dragon Poker - PvE 01'


def open_store(client, installed):
    try:
        if PLAY in installed:
            client.call('POST',client.path+'/action',dict(op='intent',intent=dict(
                action='android.intent.action.VIEW',package=PLAY,data='market://details?id='+PACKAGE)))
        else:
            client.call('POST',client.path+'/action',dict(op='url',
                        url='https://play.google.com/store/apps/details?id='+PACKAGE))
    except RuntimeError:
        print('未能自動開啟商店。請在雲手機上查看 Google Play。',flush=True)


def manual(client, *, play_now=False):
    installed=client.call('POST',client.path+'/action',{'op':'installed'}).get('packages',[])
    if play_now:
        print('正在打開 Google Play 的日版遊戲頁面。',flush=True)
        open_store(client,installed)
    elif PACKAGE in installed:
        client.act({'op':'open_app','package':PACKAGE})
    else:
        print('未找到遊戲，正在開啟 Google Play 的日版遊戲頁面。',flush=True)
        open_store(client,installed)
    webbrowser.open(DASHBOARD)
    print(f'在控制台選「{LABEL}」，打開手機畫面。',flush=True)
    print('若出現 Google Play 登入頁，請直接在雲手機登入能取得日版遊戲的帳戶。')
    print('請勿在終端機或對話輸入密碼、驗證碼或引繼碼。')
    print('登入後在 Google Play 查看「ドラゴンポーカー」，按畫面指示開啟或安裝。')
    print('這個終端機只接受以下操作，之後按 Return。',flush=True)
    print('  p   打開日版遊戲商店頁\n  g   再開遊戲\n  直接按 Return   關機\n最長 10 分鐘，不會自動續時。',flush=True)
    deadline=time.monotonic()+600
    wall_deadline=time.time()+600
    while time.monotonic()<deadline and time.time()<wall_deadline:
        if not select.select([sys.stdin],[],[],max(0,min(1,deadline-time.monotonic())))[0]:
            continue
        try:
            cmd=sys.stdin.readline().strip().lower()
        except (OSError,ValueError):
            break
        if not cmd or time.monotonic()>=deadline or time.time()>=wall_deadline:
            break
        if cmd=='p':
            open_store(client, installed)
        elif cmd=='g':
            client.act({'op':'open_app','package':PACKAGE})
        else:
            print('只接受 p、g 或直接按 Return。',flush=True)


def verify_phone(client, name, expected_label=LABEL):
    info = client.call('GET', client.path)['device']
    if info.get('name') != name:
        raise RuntimeError('Clousd 回傳的裝置識別碼不相符，沒有開機。')
    records = [info]
    # The detail endpoint sometimes returns just a name and state.
    if not info.get('label') or not info.get('state'):
        rows = [item for item in client.devices() if item.get('name') == name]
        if len(rows) != 1:
            raise RuntimeError('裝置清單找不到唯一的測試手機，沒有開機。')
        records.extend(rows)
    if not expected_label or {row['label'] for row in records if row.get('label')} != {expected_label} or any(
            row.get('kind') not in (None, 'cloud') for row in records):
        raise RuntimeError('未能確認這部手機是指定的 Dragon Poker 測試機，沒有開機。')
    states = {row.get('state') for row in records if row.get('state')}
    if not states:
        raise RuntimeError('未取得裝置狀態，沒有開機。')
    return states == {'stopped'}


def main(*, play_now=False):
    name = json.loads(Path('private/probe.json').read_text())['name']
    client = Clousd(api_key(), name)
    if not verify_phone(client,name):
        print('手機已啟動或正在轉換狀態，請從控制台管理用量。')
        webbrowser.open(DASHBOARD)
        return
    before=client.call('GET','/balance')
    if before['balance_cents'] < 50:
        raise RuntimeError('請先檢查帳戶餘額。')
    print('現有餘額',before['balance'])
    if play_now:
        print('直接啟動日版商店頁，使用現有餘額，開機後最多操作 10 分鐘。')
    else:
        print('手機仍然關機。按 Return 才會使用按量分鐘和流量，開機後最多操作 10 分鐘。')
    print('登入時此程式不會截圖、讀取螢幕內容或代填帳戶。請保留視窗，避免 Mac 睡眠。')
    if not play_now and input('按 Return 開機，輸入其他內容取消 > '):
        return
    print('正在啟動手機。請保留這個視窗。', flush=True)
    with client.lease(True):
        manual(client, play_now=play_now)
        print('正在關機，請稍候。',flush=True)
    print('已核對關機。餘額',client.call('GET','/balance')['balance'])


if __name__=='__main__':
    def end(*_):
        raise SystemExit(0)
    for sig in [signal.SIGHUP,signal.SIGTERM,signal.SIGINT]:
        signal.signal(sig,end)
    parser=argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('--play-now', action='store_true',help='Start the named cloud phone and open the Play listing immediately using the prepaid balance.')
    try:
        main(play_now=parser.parse_args().play_now)
    except (RuntimeError, OSError, KeyError, ValueError) as e:
        print('未能完成操作。',str(e) if isinstance(e,RuntimeError) else type(e).__name__,file=sys.stderr)
        print('請在控制台核對電源狀態。',DASHBOARD,file=sys.stderr)
        raise SystemExit(1)
