from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from threading import Event, Lock, Thread
from tempfile import TemporaryDirectory
import time

from drapo.device import Clousd, StartRejected, api_key
from drapo.quests import CATALOGUE, preview_steps, select_route
from drapo.registration import discover, learn, Unrecognized
from drapo.route import known_route
from drapo.stamina import READER
from scripts.farm import options, session
from scripts.play_session import verify_phone


ROOT=Path('private/dashboard')
RUNS_DIR=Path('private/runs')
PAGES={
    'start':'進入遊戲','startup_retry':'重試登入','startup_timeout':'重試連線',
    'collab_bonus':'關閉合作登入獎勵','clear_notice':'關閉通關通知',
    'daily_bonus':'確認每日合作登入獎勵',
    'dungeon':'Sora · 普通地下城','everyone':'みんなと冒険開始','area':'旅立ちエリア',
    'special':'Sora · 特別活動','event_list':'らんま1/2 コラボ','collab':'コラボダンジョンへ',
    'level_energy':'升級回復體力','results':'結算獎勵','teammates':'離開隊友名單',
}
SP={'open':'開啟 SP 選單','absolute':'選擇絶発','shuffle3':'選擇洗牌 3','armed':'已確認選用絶発',
    'wcombo':'選擇 W 合體','wcombo_armed':'已確認選用 W 合體',
    'redrawn':'已核對新手牌','hand_unconfirmed':'未核對到手牌，略過這手',
    'menu_unconfirmed':'未確認選單，略過技能','selection_unconfirmed':'未能確認選技'}
STOPS={'no_recognized_action':'未辨認到下一步，已停止','home_unverified':'未能核對 Sora 首頁',
       'login_unavailable':'登入重試後仍未能連線','stp_unavailable':'遊戲體力不足，沒有出發',
       'cost_changed':'未能確認關卡的 STP 消耗，沒有出發',
       'stp_unverified':'未能確認目前體力，沒有出發',
       'defeat':'戰敗，沒有復活或再進場','clear_unverified':'沒有看見通關提示，暫停計數並結束',
       'quest_closed':'活動已截止，沒有出發','finish_round':'已按要求結束'}


def utc():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def catalogue(quests=None):
    return [dict(id=q.key,title=q.title,jp=q.jp,event=q.event,stp=q.stp,level=q.difficulty,
                 until=q.until.isoformat() if q.until else None,expired=q.expired(),unlock=q.unlock,
                 custom=bool(q.folder))
            for q in (CATALOGUE if quests is None else quests).values()]


def cents(amount):
    if isinstance(amount,str) and re.fullmatch(r'\$[0-9]{1,5}\.[0-9]{2}',amount):
        return int(amount[1:].replace('.',''))
    return None


def device_cache(path):
    try:
        data=json.loads(path.read_text())
        stamp=datetime.fromisoformat(data['time'])
        state=data['state']
        balance=data.get('balance')
        if (stamp.tzinfo is None or state not in ('stopped','busy','unknown','running','starting')
                or balance is not None and cents(balance) is None):
            return {}
        return dict(time=stamp.astimezone(timezone.utc).isoformat(),state=state,balance=balance)
    except (OSError,ValueError,TypeError,KeyError):
        return {}


def save(path, obj):
    tmp=path.with_suffix('.new')
    tmp.write_text(json.dumps(obj,ensure_ascii=False))
    tmp.replace(path)


def handset():
    name=json.loads(Path('private/probe.json').read_text())['name']
    return Clousd(api_key(),name)


@contextmanager
def exclusive(path=Path('private/farm.lock')):
    with path.open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield


@contextmanager
def keep_awake():
    command='/usr/bin/caffeinate'
    proc=None
    if sys.platform=='darwin' and Path(command).exists():
        proc=subprocess.Popen([command,'-is','-w',str(os.getpid())],stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        yield
    finally:
        if proc:
            proc.terminate()
            proc.wait(timeout=5)


def describe_error(error):
    if isinstance(error,BlockingIOError):
        return '已有另一個刷關程式在使用這部手機'
    if isinstance(error,StartRejected):
        return 'Clousd 拒絕開機，沒有接管手機或增值'
    reason=str(error)
    code=re.match(r'Clousd HTTP ([0-9]{3}) on ',reason)
    if code:
        return 'Clousd 查詢失敗（HTTP '+code[1]+'），已停止操作'
    if isinstance(error,TimeoutError) or type(error).__name__ in ('ReadTimeout','ConnectTimeout'):
        return '等候 Clousd 回應逾時，沒有重送開機或遊戲操作'
    if type(error).__name__ in ('ChunkedEncodingError','ConnectionError','SSLError'):
        return '與 Clousd 的連線中斷，已停止操作'
    for token,description in (
        ('STOP NOT CONFIRMED','未能核對關機，請立即查看 Clousd 裝置頁'),
        ('未接管','測試機已在使用或正在開關機，沒有接管'),
        ('沒有可用餘額','餘額不足，未開機或增值'),
        ('關卡範本','缺少辨認資料或活動已截止，沒有開機'),
        ('Local Vision reader','找不到體力辨認程式。請用 Drapo.command 重建，沒有開機'),
        ('Private key','連線檔案權限異常，未開機'),
        ('Clousd login','尚未連接 Clousd，請在專案內開啟 Connect.command'),
        ('foreground','遊戲已離開前景，停止操作'),
        ('Install Dragon Poker','自管裝置尚未安裝日版 Dragon Poker，請在 Google Play 安裝'),
        ('device geometry','自管裝置需要 20:9 直向遊戲畫面'),
        ('Wrong device','裝置識別資料與登記不符，沒有接管其他裝置'),
        ('No fresh video frames','未能及時取得新畫面，已停止操作'),
        ('WebRTC','串流中斷，已停止操作'),
        ('Power operation not confirmed: start','Clousd 未確認開機，沒有進入遊戲'),
        ('Power operation not confirmed: stop','Clousd 未確認關機，請核對裝置狀態'),
        ('Power operation','無法確認雲手機電源狀態'),
        ('network unavailable','雲手機網絡未就緒'),
        ('Cloud read unavailable','Clousd 的狀態查詢暫時失敗'),
        ('Clock changed','電腦曾睡眠或時鐘變動，已停止操作'),
        ('Phone is not running','手機仍未準備就緒，沒有進入遊戲'),
        ('Cloud rate limit','Clousd 暫時限制查詢，已停止操作'),
        ('Calibration','無法核對關卡樣本'),('Missing menu','關卡樣本尚未備妥'),
    ):
        if token in reason:
            return description
    return '連線或畫面核對失敗，已停止操作'


class Panel:
    def __init__(self, send, *, root=ROOT, offline=False):
        self.send=send
        self.root=root
        root.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.offline=offline
        self.thread=None
        self.stop=Event()
        self.finish=Event()
        self.closing=Event()
        self.current=None
        self.device=max((device_cache(root/'status.json'),device_cache(root.parent/'last_status.json')),
                        key=lambda x:x.get('time',''))
        self.learned=root.parent/'activities'
        self.quests=CATALOGUE.copy()
        for q in discover(self.learned):
            self.quests[q.key]=q
        self.history=[]
        for path in sorted(root.glob('session-*.json'),reverse=True)[:40]:
            try:
                if path.stat().st_size>100_000:
                    continue
                data=json.loads(path.read_text())
                if isinstance(data,dict) and data.get('id') in self.quests and isinstance(data.get('events'),list):
                    self.history.append(data)
            except (TypeError,ValueError,OSError):
                pass

    def issue(self,text):
        self.send(dict(type='issue',text=text))

    def handle(self,cmd):
        if not isinstance(cmd,dict) or self.closing.is_set():
            return
        op=cmd.get('action')
        if op=='hello':
            self.send(dict(type='ready',device=self.device,entries=catalogue(self.quests),
                           history=self.history,offline=self.offline,current=self.current))
            return
        if op in ('quit','stop','finish'):
            if op=='finish':
                self.finish.set()
            else:
                self.stop.set()
                if op=='quit':
                    self.closing.set()
            return
        if op not in ('preview','run','refresh','import'):
            self.issue('無法辨認操作')
            return
        if self.thread and self.thread.is_alive():
            self.issue('請先等候本次操作結束')
            return
        if self.offline and op!='preview':
            self.issue('離線模式不會連接雲手機')
            return
        if op=='import':
            paths=cmd.get('files')
            if not (isinstance(paths,list) and len(paths)==4 and
                    all(isinstance(path,str) for path in paths)):
                self.issue('請一次選擇同一活動的四張畫面。')
                return
            self.thread=Thread(target=self.register,args=(paths,),name='Drapo local recognition')
            self.thread.start()
            return
        if op!='refresh':
            key=cmd.get('id')
            count=cmd.get('count')
            sp=cmd.get('sp')
            if (not isinstance(key,str) or key not in self.quests or self.quests[key].unlock
                    or type(count) is not int or not 1<=count<=20 or sp not in ('off','absolute','both')):
                self.issue('請核對關卡、難度、輪數及 SP 模式')
                return
            if op=='run' and (cmd.get('confirmed') is not True or self.quests[key].expired()):
                self.issue('活動已截止或尚未確認開機')
                return
        self.stop.clear()
        self.finish.clear()
        self.thread=Thread(target=self.refresh if op=='refresh' else self.work,
                           args=() if op=='refresh' else (op,key,count,sp),name='Drapo')
        self.thread.start()

    def close(self):
        self.closing.set()
        self.stop.set()
        if self.thread:
            self.thread.join()

    def set_device(self,state,balance=None):
        self.device=dict(state=state,time=utc(),balance=balance)
        try:
            save(self.root/'status.json',self.device)
        except OSError:
            pass

    def refresh(self):
        try:
            with exclusive():
                phone=handset()
                idle=verify_phone(phone,phone.name)
                balance=phone.call('GET','/balance')['balance']
                self.set_device('stopped' if idle else 'busy',balance)
            self.send(dict(type='refreshed',device=self.device))
        except Exception as e:
            self.send(dict(type='refreshed',error=describe_error(e),device=self.device))

    def register(self, paths):
        try:
            base=known_route('private/pve','local')
            q=learn(paths,base,folder=self.learned)
            self.quests[q.key]=q
            self.send(dict(type='imported',id=q.key,entries=catalogue(self.quests)))
        except Unrecognized as error:
            self.issue(str(error))
        except Exception:
            self.issue('畫面或按鈕未能通過離線核對，沒有加入活動。')

    def update(self, line='', *, phase=None, tone='normal'):
        d=self.current
        if phase:
            d['phase']=phase
        if line:
            elapsed=int(time.monotonic()-self.begin)
            d['events']=d['events'][-69:]+[dict(t=elapsed,text=line,tone=tone)]
        self.send(dict(type='progress',current=d.copy(),device=self.device))

    def status(self,phase,**data):
        if phase=='idle':
            self.initial_balance=cents(data.get('balance'))
            self.set_device('stopped',data.get('balance'))
            self.update('已核對測試機與餘額')
        elif phase=='boot':
            self.set_device('starting',self.device.get('balance'))
            self.update('正在按量啟動雲手機',phase='boot')
        elif phase=='login':
            self.set_device('running',self.device.get('balance'))
            self.update('手機已啟動，等候遊戲載入',phase='login')
        elif phase=='shutdown':
            self.update('正在關機及核對裝置狀態',phase='shutdown')
        elif phase=='off':
            self.set_device('stopped')
            self.update('已核對關機',phase='off',tone='good')
        elif phase=='balance':
            self.set_device('stopped',data.get('balance'))
            amount=cents(data.get('balance'))
            if self.initial_balance is not None and amount is not None:
                self.current['balanceChangeCents']=amount-self.initial_balance
        elif phase=='balance_unknown':
            self.update('未取得最新餘額',tone='warn')

    def page_name(self,name):
        q=self.quests[self.current['id']]
        label=q.jp+(' · '+q.difficulty if q.event else '')
        return dict(stage=label,difficulty=label,depart='出發 · '+label,
                    event_list='活動 · '+q.jp,collab='前往活動地下城').get(name,PAGES.get(name,'核對關卡'))

    def report(self,**data):
        data.pop('device',None)
        if self.log:
            print(json.dumps(dict(data,utc=utc()),ensure_ascii=False),file=self.log,flush=True)
        d=self.current
        if 'round_start' in data:
            offset=getattr(self,'round_offset',0)
            self.round_label=f"第 {offset+data['round_start']} / {offset+d['count']} 輪"
            self.update(self.round_label+' · 正在選擇關卡',phase='navigate')
        elif getattr(self,'round_label',None) and (data.get('entered_battle') or data.get('page')=='depart'):
            if d['phase']!='battle':
                self.update(self.round_label+' · 戰鬥中',phase='battle')
        elif 'page' in data:
            name=data['page']
            if name=='depart':
                phase='battle'
            elif name in ('level_energy','results','teammates'):
                phase='results'
            else:
                phase='navigate'
            self.update(self.page_name(name),phase=phase)
        elif 'stamina' in data:
            self.update(f"核對體力 {data['stamina']}/{data['capacity']} STP")
        elif 'victory' in data:
            d['victories']=data['victory']
            if not getattr(self,'round_label',None):
                self.update('已確認通關，等待結算',phase='results',tone='good')
        elif 'defeat' in data:
            self.update('已確認戰敗，等待返回選單',phase='results',tone='warn')
        elif 'returned' in data:
            d['done']=data['results']
            if data.get('loss_returned') or data.get('outcome_unknown'):
                if data.get('outcome_unknown'):
                    d['outcome_unknown']=True
                    self.reason='已回到選單，勝負未確認，沒有再進場'
                else:
                    self.loss_returned=True
                    self.reason='戰敗後已回到選單，沒有再進場'
                label=getattr(self,'round_label',None) or f"第 {d['done']} 輪"
                self.update(label+' · '+self.reason,phase='returned',tone='warn')
                return
            line=self.round_label+' · 已通關並完成結算' if getattr(self,'round_label',None) else '已回到選單，完成第 '+str(d['done'])+' 輪'
            self.update(line,phase='returned',tone='good')
        elif 'pick' in data and data.get('sent'):
            d['sent']+=1
            d['hand']=data['hand']
            d['field']=data['field']
            d['rank']=str(data['pick']['rank'])
            self.update('出牌 '+d['rank']+'  ·  '+str(data['total_ms'])+' ms',phase='battle')
        elif data.get('play')=='seen_on_field':
            d['verified']+=1
            self.update('已確認手牌上場',tone='good')
        elif data.get('play')=='unverified':
            self.update('未核對到出牌結果，不重出',tone='warn')
        elif data.get('sp') in SP:
            self.update(SP[data['sp']])
        elif data.get('sp_result')=='banner_seen':
            self.update('已核對絶発提示與出牌',tone='good')
        elif data.get('sp_result')=='expired':
            self.update('未能確認絶発效果，不會再次選技',tone='warn')
        elif 'reconnect' in data:
            self.update('正在重連畫面',tone='warn')
        elif data.get('stopped') in STOPS:
            self.reason=STOPS[data['stopped']]
            self.update(self.reason,tone='warn')
        elif 'confirmed_cards' in data:
            d['verified']=data['confirmed_cards']
            d['done']=data.get('completed',d['done'])

    def preview(self,key):
        base=known_route(Path('private/pve'),'local')
        route=select_route(base,key,preview=True,entry=self.quests[key])
        for name,cost in preview_steps(route):
            if self.stop.is_set():
                break
            self.update('辨認到 '+self.page_name(name),phase='preview',tone='good')
            if not cost:
                self.update('樣本顯示紅色費用，實跑時再核對體力',tone='warn')
            self.stop.wait(.19)
        if self.stop.is_set():
            return 'stopped','離線檢查已取消'
        return 'success','已核對整條選單路線，沒有開機或出牌'

    def live(self,key,count,sp,stamp):
        if sys.platform=='darwin' and not (READER.is_file() and os.access(READER,os.X_OK)):
            raise RuntimeError('Local Vision reader missing')
        args=options(count,sp)
        args.quest=key
        args.quest_entry=self.quests[key]
        args.status=self.status
        args.report=self.report
        args.finish_round=self.finish
        args.limit=10+count*38
        args.seconds=150+count*(480 if self.quests[key].event else 360)
        with exclusive(),keep_awake():
            phone=handset()
            logs=RUNS_DIR
            logs.mkdir(exist_ok=True,mode=0o700)
            with (logs/(stamp+'.jsonl')).open('x') as self.log:
                done=session(phone,args,self.stop)
        if done==count:
            return 'success','已完成 '+str(done)+' 輪'
        if self.stop.is_set() or self.finish.is_set():
            return 'stopped','已依要求停止'
        return 'incomplete',self.reason or '已達本次操作或時間上限'

    def work(self,mode,key,count,sp):
        stamp=datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')
        self.begin=time.monotonic()
        self.initial_balance=None
        self.reason=''
        self.log=None
        self.current=d=dict(mode=mode,id=key,count=count,sp=sp,started=utc(),phase='check',
                            done=0,sent=0,verified=0,events=[])
        self.update('檢查本機關卡資料')
        try:
            result,message=(self.preview(key) if mode=='preview' else self.live(key,count,sp,stamp))
        except Exception as e:
            result,message='error',describe_error(e)
            if mode=='run' and d['phase'] not in ('off','check'):
                self.set_device('unknown')
                if getattr(getattr(self,'tenant',None),'provider',None)=='vmos':
                    message='VMOS 工作中斷，請在 VMOSCloud 核對原機及 ADB 狀態。'
                elif not isinstance(e,StartRejected) and getattr(getattr(self,'tenant',None),'provider',None)!='adb':
                    message+='。未核對關機，請查看 Clousd 裝置頁'
        power=self.device.get('state') if mode=='run' and d['phase']!='check' else None
        d.update(result=result,message=message,seconds=round(time.monotonic()-self.begin),power=power)
        self.history=[d]+self.history[:39]
        self.current=None
        try:
            save(self.root/('session-'+stamp+'.json'),d)
        except OSError:
            d['saveError']=True
        self.send(dict(type='end',summary=d,device=self.device,history=self.history))


def main():
    os.umask(0o077)
    logging.disable(logging.WARNING)
    mutex=Lock()
    def send(message):
        try:
            with mutex:
                print(json.dumps(message,ensure_ascii=False,separators=(',',':')),flush=True)
        except (BrokenPipeError,OSError):
            panel.stop.set()
            panel.closing.set()
    scratch=TemporaryDirectory() if '--offline-only' in sys.argv else None
    panel=Panel(send,root=Path(scratch.name) if scratch else ROOT,offline=scratch is not None)
    def shutdown(*_):
        panel.stop.set()
        panel.closing.set()
        raise SystemExit
    for sig in (signal.SIGINT,signal.SIGTERM,signal.SIGHUP):
        signal.signal(sig,shutdown)
    try:
        for line in sys.stdin:
            if len(line)>8192:
                continue
            try:
                panel.handle(json.loads(line))
            except ValueError:
                panel.issue('收到無效指令')
            if panel.closing.is_set():
                break
    finally:
        panel.close()
        if scratch:
            scratch.cleanup()


if __name__=='__main__':
    main()
