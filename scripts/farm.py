"""Bounded one-click run for the single enrolled test handset."""
import argparse
import asyncio
import fcntl
import json
from datetime import datetime,timezone
from pathlib import Path
import signal
from statistics import median
import sys
from threading import Event
from types import SimpleNamespace

from drapo.device import Clousd, api_key
from drapo.policy import warm_policy
from drapo.route import known_route
from drapo.stream import run_live
from scripts.play_session import LABEL, verify_phone

PAGES={'start':'進入遊戲','startup_retry':'登入時遇到通訊錯誤，重試一次',
       'startup_timeout':'登入逾時，重試一次','dungeon':'選擇普通地下城',
       'everyone':'開始組隊','area':'選擇旅立ちエリア','stage':'選擇冒険をはじマローン！',
       'grassland':'進入はじまりの草原','level_energy':'關閉升級提示',
       'results':'離開結算頁','teammates':'跳過隊友名單'}


def reporter(log):
    timings=[]
    sp_counts={'absolute':0,'shuffle3':0,'armed':0,'redrawn':0}
    steps={'open':'開啟 SP 選單','absolute':'已送出絶発選擇，等待畫面核對',
           'shuffle3':'已送出洗牌選擇，等待新手牌','armed':'畫面已確認選用絶発',
           'redrawn':'已核對洗牌後的手牌，重新選牌',
           'hand_unconfirmed':'未核對到可操作的手牌，跳過這手',
           'menu_unconfirmed':'選單未能核對，略過技能',
           'selection_unconfirmed':'未確認技能選擇，只按新畫面決定出牌'}
    def report(**data):
        data.pop('device',None)
        data['utc']=datetime.now(timezone.utc).isoformat(timespec='milliseconds')
        print(json.dumps(data,ensure_ascii=False),file=log,flush=True)
        if 'page' in data:
            print('  '+PAGES.get(data['page'],data['page']))
        elif 'sp' in data:
            step=data['sp']
            if step in sp_counts:
                sp_counts[step]+=1
            print('  '+steps.get(step,step))
        elif data.get('sp_result')=='banner_seen':
            print('  ✓ 已看見絶発提示、SP 扣減及所選手牌上場')
        elif data.get('sp_result')=='expired':
            print('  未看齊絶発提示和出牌證據，沒有重試。')
        elif 'pick' in data:
            if data.get('sent'):
                timings.append(data['total_ms'])
            field=' '.join(data['field']) or '先手'
            hand=' '.join(data['hand'])
            badges=data.get('situation',{}).get('skills',[])
            slot=data['pick'].get('slot')
            skill='（攻擊技能）' if slot and slot<=len(badges) and badges[slot-1]=='attack' else ''
            print(f"  場上 {field}  ｜  手牌 {hand}  →  出 {data['pick']['rank']}{skill}，操作回覆 {data['total_ms']} ms")
        elif data.get('play')=='seen_on_field':
            print('  ✓ 畫面已確認出牌')
        elif data.get('play')=='unverified':
            print('  未能從畫面確認這手，沒有重出。')
        elif 'returned' in data:
            print(f"已回到選單，完成 {data['results']} 輪。")
        elif 'reconnect' in data:
            print('  畫面連線中斷，正在重新連接。')
        elif data.get('stopped')=='no_recognized_action':
            print('  未見已知操作，停止本次刷關。')
        elif data.get('stopped')=='home_unverified':
            print('  未能核對登記角色的遊戲首頁，沒有進入關卡或出牌。')
        elif data.get('stopped')=='login_unavailable':
            print('  遊戲連線重試兩次後仍未能登入，停止本次刷關。')
        elif 'confirmed_cards' in data:
            if timings:
                print(f"畫面確認出牌 {data['confirmed_cards']}/{len(timings)} 手，"
                      f"操作回覆中位數 {median(timings):,.0f} ms。")
            else:
                print('本次沒有送出牌。')
            if sp_counts['absolute']:
                print(f"畫面確認選用絶発 {sp_counts['armed']}/{sp_counts['absolute']} 次。")
            if sp_counts['shuffle3']:
                print(f"畫面確認新手牌 {sp_counts['redrawn']}/{sp_counts['shuffle3']} 次。")
            if data.get('discarded'):
                print(f"已取消 {data['discarded']} 次未通過畫面或時間核對的操作。")
    return report


def options(count,sp='absolute'):
    if not 1<=count<=20:
        raise ValueError('輪數請填 1 至 20。')
    from drapo.strategies import STRATEGIES
    if sp not in STRATEGIES:
        raise ValueError('未知的 SP 模式。')
    return SimpleNamespace(execute=True,launch=True,network_check=True,grassland=True,team='mixed',idle=100,
                           route=Path('private/pve'),seconds=120+count*360,sp=sp,
                           runs=count,limit=7+25*count)


def session(phone, args, stop):
    status=getattr(args,'status',None)
    def update(phase, message, **data):
        if status is None:
            print(message)
        else:
            status(phase,**data)
    def show_balance():
        try:
            after=phone.call('GET','/balance')['balance']
        except (OSError,RuntimeError,ValueError,KeyError,TypeError):
            update('balance_unknown','未取得最新餘額。')
        else:
            update('balance','餘額 '+after,balance=after)
    if not verify_phone(phone,phone.name,getattr(args,'phone_label',LABEL)):
        raise RuntimeError('測試手機正在運作或轉換電源狀態，未接管。')
    before=phone.call('GET','/balance')
    update('idle','現有餘額 '+before['balance'],balance=before['balance'])
    if before['balance_cents']<1:
        raise RuntimeError('Clousd 沒有可用餘額，沒有開機或增值。')
    try:
        if getattr(args, 'visual_route', None) is not None:
            args.calibrated = args.visual_route
        else:
            args.calibrated=known_route(args.route,phone.name)
        if getattr(args,'quest',None) and getattr(args, 'visual_route', None) is None:
            from drapo.quests import select_route
            args.calibrated=select_route(args.calibrated,args.quest,entry=getattr(args,'quest_entry',None))
            if getattr(args,'identity',None):
                args.identity.replace_names(args.calibrated)
    except (ValueError,OSError,KeyError) as err:
        raise RuntimeError('本機關卡範本不完整，沒有開機。') from err
    if not getattr(args,'inspect_account',None):
        warm_policy(args.team)
        warm_policy('cpu')
    if stop.is_set():
        return 0
    update('boot',f'正在按量開機，最多刷 {args.runs} 輪。保持視窗開啟，按 Ctrl+C 可提早結束。')
    try:
        with phone.lease(True):
            count=0
            try:
                if getattr(args,'phone_label',None) and not stop.is_set():
                    # Restoring a stored phone can change what is listed while
                    # starting. Re-check the label before opening the game.
                    if verify_phone(phone,phone.name,args.phone_label) or phone.state()!='running':
                        raise RuntimeError('Phone is not running')
                update('login','雲手機已開機，正在等待遊戲連線就緒，約需一分鐘。')
                if not stop.is_set():
                    runner=getattr(args,'inspect_account',None) or run_live
                    count=asyncio.run(runner(phone,args,stop))
            finally:
                update('shutdown',f'已確認回到選單 {count} 次。正在關機。')
    except Exception:
        # A gameplay or transport error may have triggered a *successful*
        # shutdown. Make that independently verifiable to the operator.
        try:
            if phone.state()=='stopped' and any(
                    d.get('name')==phone.name and d.get('state')=='stopped'
                    for d in phone.devices()):
                update('off','本輪未完成，已核對關機。')
                show_balance()
        except (KeyError,RuntimeError,OSError,ValueError):
            pass
        raise
    update('off','已核對關機。')
    show_balance()
    return count


def main():
    parser=argparse.ArgumentParser(description='開啟測試機，進行有上限的普通草原 PvE。')
    parser.add_argument('count',nargs='?',type=int,default=1)
    parser.add_argument('--sp',choices=('off','absolute','both'),default='absolute',
                        help='off 僅出牌，absolute 可選用絶発，both 也可洗牌 3。')
    parsed=parser.parse_args()
    arg=options(parsed.count,parsed.sp)
    name=json.loads(Path('private/probe.json').read_text())['name']
    phone=Clousd(api_key(),name)
    stop=Event()
    for sig in (signal.SIGINT,signal.SIGTERM,signal.SIGHUP):
        signal.signal(sig,lambda *_:stop.set())
    with Path('private/farm.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('已有刷關程式運行。') from None
        logs=Path('private/runs')
        logs.mkdir(mode=0o700,exist_ok=True)
        filename=logs/(datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')+'.jsonl')
        with filename.open('x') as log:
            arg.report=reporter(log)
            print('本機紀錄',filename)
            completed=session(phone,arg,stop)
    if completed!=arg.runs:
        print('未完成全部輪數，已結束本次測試。')
        return 1
    return 0


if __name__=='__main__':
    try:
        sys.exit(main())
    except (RuntimeError,ValueError,OSError,KeyError) as err:
        print(str(err) if isinstance(err,(RuntimeError,ValueError)) else type(err).__name__,
              file=sys.stderr)
        print('如未收到關機確認，請核對 https://clousd.com/app/devices.php',file=sys.stderr)
        raise SystemExit(1)
