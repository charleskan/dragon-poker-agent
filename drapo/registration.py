from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from unicodedata import normalize as canonical

import cv2 as cv
import numpy as np

from .quests import Quest, ROOT, ROLE, OK, read, select_route, preview_steps
from .device import Frame, PACKAGE
from .route import Route
from .stamina import text_lines

FOLDER=Path('private/activities')
PAGES=('event_list','collab','difficulty','depart')
JST=timezone(timedelta(hours=9))
LEVELS=('初級','上級','鬼級','竜級','神級','竜王級','真竜王級','超竜皇級')
DATE=re.compile(r'(\d{1,2})/(\d{1,2})(\d\d):(\d\d)[～~〜](\d{1,2})/(\d{1,2})(\d\d):(\d\d)まで')


class Unrecognized(ValueError):
    pass


def one(rows, message):
    found=list(rows)
    if len(found)!=1:
        raise Unrecognized(message)
    return found[0]


def clean(text):
    return re.sub(r'\s+','',canonical('NFKC',text))


def load_screen(path):
    if (path.suffix.lower() not in ('.png','.jpg','.jpeg') or not path.is_file() or
            path.stat().st_size>12_000_000):
        raise Unrecognized('請選擇 12 MB 以內的 PNG 或 JPEG。')
    frame=cv.imread(str(path))
    if frame is None:
        raise Unrecognized('有一張圖片無法開啟。')
    h,w=frame.shape[:2]
    if not (540<=w<=2160 and abs(h/w-20/9)<.003):
        raise Unrecognized('需要完整的 20:9 直向遊戲畫面，最少 540 × 1200。')
    return cv.resize(frame,(540,1200),interpolation=cv.INTER_AREA)


def recognize(screen, *, mark_words=False, calendar_bounds=False):
    data=cv.imencode('.png',screen)[1].tobytes()
    try:
        if mark_words and calendar_bounds:
            rows = text_lines(data, mark_words=True, calendar_bounds=True)
        else:
            rows = text_lines(data, mark_words=True) if mark_words else text_lines(data)
        result = []
        for source in rows:
            row = dict(source, text=clean(source["text"]))
            if not calendar_bounds or not mark_words or "single_word" not in row:
                row.pop("_row_raw", None)
                row.pop("_at_raw", None)
                row.pop("_extent_raw", None)
            if not mark_words or "single_word" not in row:
                row.pop("_literal_button", None)
                row.pop("_button_affix", None)
                row.pop("_digit_top", None)
                row.pop("_digit_end", None)
                row.pop("_other_letter_boxes", None)
                if mark_words:
                    row.pop("words_complete", None)
                    row.pop("coin_mark_box", None)
            result.append(row)
        return result
    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
        raise Unrecognized('無法辨認畫面，請核對文字辨認程式。') from exc


def active_period(label,now):
    found=DATE.search(clean(label))
    if not found:
        raise Unrecognized('活動橫幅的起止日期不清楚。')
    m,d,h,n,em,ed,eh,en=map(int,found.groups())
    for year in (now.astimezone(JST).year-1,now.astimezone(JST).year):
        try:
            start=datetime(year,m,d,h,n,tzinfo=JST)
            end=datetime(year+int(em<m),em,ed,eh,en,tzinfo=JST)
        except ValueError:
            continue
        if start<=now<end and end-start<=timedelta(days=92):
            return end.astimezone(timezone.utc)
    raise Unrecognized('活動未開始、已截止或日期無法核對。')


def valid_level(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[一-龥々ァ-ヶぁ-んー]{1,8}級', value))


def title(row):
    match = re.fullmatch(r'(.{2,23})[【「(〔\[](.+)[」】)〕\]]', row['text'])
    if match and valid_level(match[2]):
        return match[1], match[2]


def identical(screen,reference,box):
    x,y,w,h=box
    a=cv.cvtColor(reference[y:y+h,x:x+w],cv.COLOR_BGR2GRAY)
    b=cv.cvtColor(screen[y-5:y+h+5,x-6:x+w+6],cv.COLOR_BGR2GRAY)
    return Route.locate(b,a) is not None


def row_title(row):
    left=max(271,row['x']-3)
    return left, min(534,row['x']+row['w']+3)


def extract(screens,rows,now,role_box=ROLE):
    confirm,r=one(((i,t) for i,page in enumerate(rows) for t in page
                  if 143<=t['y']<=160 and 95<t['x']<255 and title(t)),
                  '請提供清楚顯示關卡名和難度的出發確認頁。')
    jp,level=title(r)
    ref=read(ROOT/'event/beginner.png')
    if not all(identical(screens[confirm],ref,box) for box in (OK,(82,637,106,47),(220,637,104,46))):
        raise Unrecognized('未找到取消、牌組和出發三個按鈕。')
    data,ordered=extract_open(screens,rows,now,role_box,jp,level)
    if any(s is screens[confirm] for s in ordered):
        raise Unrecognized('需要同一關卡的四個不同畫面。')
    lw=(len(level)+2)*16
    data['regions']['depart']=[(r['x']-3,148,r['w']+6,25),OK,
                                (r['x']+r['w']+2-lw,148,lw,25),(220,637,104,46)]
    return data,(*ordered,screens[confirm])


def extract_open(screens,rows,now,role_box,jp,level,*,tier_offset=0):
    difficulty,r2=one(((i,t) for i,page in enumerate(rows) for t in page
                       if 270<=t['x']<=291 and 256<t['y']<952 and title(t)==(jp,level)),
                     '難度列表和出發確認頁的活動名或難度不一致。')
    index=round((r2['y']-267-tier_offset)/115)
    dy=index*115+tier_offset
    if not 0<=index<=5 or abs(r2['y']-267-dy)>5:
        raise Unrecognized('無法核對這個難度的列位置。')
    costs=''.join(t['text'] for t in sorted(rows[difficulty],key=lambda x:x['x'])
                  if t['x']>265 and abs(t['y']-316-dy)<8)
    match=re.fullmatch(r'STP最大([1-9]\d)消費全3戦',costs)
    if not match:
        raise Unrecognized('只支援能辨認兩位數 STP 消耗、全 3 戰的已開放活動。')
    cost=int(match[1])
    entry,cta=one(((i,t) for i,page in enumerate(rows) for t in page
                   if re.fullmatch(r'(?:コラボ|スペシャル|スペシャルコラボ|イベント)?ダンジョンへ',t['text'])
                   and 285<=t['y']<=566 and 215<=t['x']+t['w']/2<=325 and t['w']>170),
                  '需要有紅色「ダンジョンへ」入口的活動詳情頁。')
    header=one((t for t in rows[entry] if 100<=t['y']<254 and jp in t['text']),
               '活動詳情頁的名稱和難度列表不一致。')
    listing,banner,date=one(((i,a,b) for i,page in enumerate(rows) for a in page for b in page
                        if jp in a['text'] and 180<a['y']<986 and DATE.search(b['text'])
                        and 40<b['y']-a['y']<132 and b['y']<1030),
                       '請提供同時顯示活動名及起止日期的活動列表。')
    until=active_period(date['text'],now)
    if len({listing,entry,difficulty})!=3:
        raise Unrecognized('需要同一活動的三個不同選單。')
    if abs(date['y']-banner['y']-68)>18:
        raise Unrecognized('活動橫幅與日期的位置不符。')
    entrance=screens[entry]
    y=cta['y']+cta['h']//2
    b,g,red=cv.split(entrance[y-25:y+25,93:447])
    if ((red>90)&(g<70)&(b<70)).mean()<.11:
        raise Unrecognized('活動入口按鈕顏色不符。')
    left,right=row_title(r2)
    lw=(len(level)+2)*16
    sy=date['y']-770
    hx=max(10,header['x']-2)
    hw=min(525-hx,header['w']+5)
    regions={
      'event_list':[role_box,(111,631+sy,267,66),(113,banner['y']-3,303,24),(125,date['y']-4,292,24)],
      'collab':[role_box,(90,y-23,359,46),(hx,header['y']-2,hw,min(32,header['h']+4)),(132,122,242,53)],
      'difficulty':[(277,191,152,26),(left,264+dy,right-left,22),(right-lw,264+dy,lw,22),(426,312+dy,50,24)]}
    return dict(jp=jp,level=level,until=until.isoformat(),row=index,cost=cost,regions=regions),(
        screens[listing],screens[entry],screens[difficulty])

def signature(folder,scanned=False):
    digest=sha256()
    pages=PAGES[:-1] if scanned else PAGES
    for name in ('profile.json',*(p+'.png' for p in pages)):
        path=folder/name
        if path.is_symlink() or path.stat().st_size>6_000_000:
            raise ValueError('Unexpected activity sample')
        digest.update(sha256(path.read_bytes()).digest())
    return ('scan-' if scanned else 'evt-')+digest.hexdigest()[:24]


def profile(folder,scanned=False):
    if folder.is_symlink() or folder.name!=signature(folder,scanned):
        raise ValueError('Invalid event profile digest')
    data=json.loads((folder/'profile.json').read_text())
    end=datetime.fromisoformat(data['until'])
    if (data['level'] not in LEVELS or end.tzinfo is None or not 0<=data['row']<=5
            or not 10<=data['cost']<=99 or not 2<=len(data['jp'])<=23):
        raise ValueError('Invalid event metadata')
    return Quest(folder.name,data['jp'],data['jp'],data['row'],data['cost'],data['level'],end,folder=folder,scanned=scanned)


def discover(folder=FOLDER):
    for file in sorted(folder.glob('evt-*')):
        try:
            yield profile(file)
        except (KeyError,ValueError,TypeError,OSError):
            continue


def apply(route):
    q=route.quest
    if profile(q.folder,q.scanned)!=q:
        raise ValueError('Unexpected profile')
    regions=json.loads((q.folder/'profile.json').read_text())['regions']
    for key in (PAGES[:-1] if q.scanned else PAGES):
        boxes=regions[key]
        x,y,w,h=boxes[1]
        cx,cy=x+w/2,y+h/2
        if (len(boxes)!=4 or
            key=='event_list' and not (180<cx<355 and 128<cy<950) or
            key=='collab' and not (215<cx<325 and 290<cy<600) or
            key=='difficulty' and not (280<cx<505 and abs(cy-275-115*q.row)<4) or
            key=='depart' and tuple(boxes[1])!=OK):
            raise ValueError('Unexpected activity layout')
        route.sample(key,q.folder/(key+'.png'),*boxes)


def learn(paths,base,*,folder=FOLDER,now=None,identity=None,role_box=ROLE):
    if len(paths)!=4:
        raise Unrecognized('請一次選擇四張截圖，順序不限。')
    ref=read(ROOT/'home.png')
    screens=[load_screen(Path(p)) for p in paths]
    if not all(identity.owns(s) if identity else identical(s,ref,ROLE) for s in screens):
        raise Unrecognized('四張畫面都必須來自這部手機已登記的角色。')
    rows=[recognize(s) for s in screens]
    data,ordered=extract(screens,rows,now or datetime.now(timezone.utc),role_box)
    return save(data,ordered,base,folder)


def save(data,ordered,base,folder,*,scanned=False):
    folder.mkdir(mode=0o700,exist_ok=True,parents=True)
    with TemporaryDirectory(dir=folder) as tmp:
        draft=Path(tmp)/'new'
        draft.mkdir(mode=0o700)
        for key,screen in zip(PAGES,ordered):
            keep=np.zeros_like(screen)
            boxes=data['regions'][key].copy()
            if key=='difficulty':
                boxes.append((270,310+115*data['row'],227,31))
            for x,y,w,h in boxes:
                yy=slice(max(0,y-4),y+h+4)
                xx=slice(max(0,x-4),x+w+4)
                keep[yy,xx]=screen[yy,xx]
            if not cv.imwrite(str(draft/(key+'.png')),keep):
                raise OSError('Cannot save label')
        (draft/'profile.json').write_text(json.dumps(data,ensure_ascii=False))
        verified=draft.rename(Path(tmp)/signature(draft,scanned))
        q=profile(verified,scanned)
        route=select_route(base,q.key,preview=True,entry=q)
        list(preview_steps(route))
        for key,screen in zip(PAGES,ordered):
            hit=route.match(Frame(screen,PACKAGE,1080,2400))
            if not hit or hit[0]!=key:
                raise Unrecognized('畫面有多個相似按鈕，沒有加入活動。')
        dest=folder/q.key
        if not dest.exists():
            verified.rename(dest)
        return profile(dest,scanned)
