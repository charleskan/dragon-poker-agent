"""One guarded change of device and one attempt on the beginner quest."""
import asyncio
from pathlib import Path
import re
import threading
import time

import cv2 as cv

from drapo.device import PACKAGE
from drapo.quests import CATALOGUE
from drapo.registration import recognize
from drapo.semantic import Router
from drapo.stream import run_live
from portal.cloud_vision import CloudRoute
from portal.identity import Identity, tag
from portal.menus import Labels, normalize
from portal.transfer_screen import Field, Page, UNKNOWN, classify, rectangles, red_ok
from scripts.farm import options, PAGES
from scripts.vmos_trial import require
from scripts.vmos_clipboard import clipboard


def title(image):
    # Compare the entire red change-device label against the operator's empty-title sample.
    ref = cv.imread("/trial/title-button.png")
    require(ref is not None and ref.shape[:2] == (45, 256))
    roi = image[790:1160,260:540]
    best = 0
    point = None
    for width in range(146,221,2):
        sample = cv.resize(ref,(width,round(width*45/256)),interpolation=cv.INTER_AREA)
        _,score,_,(x,y) = cv.minMaxLoc(cv.matchTemplate(roi,sample,cv.TM_CCOEFF_NORMED))
        if score > best:
            best = score
            point = (260+x+width//2,790+y+sample.shape[0]//2)
            diff = cv.absdiff(roi[y:y+sample.shape[0],x:x+width],sample).mean()
    if best >= .88 and diff < 23:
        return point


def read_page(image, keyboard=False, typed=False):
    im = normalize(image).copy()
    bars = rectangles(im)
    if not bars and not keyboard and not typed:
        match = title(im)
        reference = Path("/trial/pre-input.png")
        if match and reference.is_file():
            ref = cv.imread(str(reference))
            # Match both the change-device label and the entire undimmed game logo.
            if ref.shape == im.shape and cv.absdiff(ref[546:710],im[546:710]).mean() < 10:
                return Page("title",match,start=(267,621))
    if typed and len(bars) != 2:
        return UNKNOWN
    for x,y,w,h,*_ in bars:
        im[y:y+h,x:x+w] = 255
    if len(bars)==2 and Path("/trial/empty-only.png").is_file():
        ref = cv.imread("/trial/empty-only.png")
        boxes = ((340,459,96,442),(482,510,95,196),(548,575,95,196),(638,683,150,250))
        if (ref is not None and ref.shape == im.shape and
                all(cv.absdiff(im[a:b,c:d],ref[a:b,c:d]).mean()<5 for a,b,c,d in boxes)
                and all(abs(x-95)<4 and abs(y-expected)<4 and abs(w-346)<4 and abs(h-30)<4
                        for (x,y,w,h,*_),expected in zip(bars,(512,579)))):
            fields = tuple(Field((x+w//2,y+h//2),bool(filled),bool(caret and keyboard))
                           for x,y,w,h,filled,caret in bars)
            target = red_ok(im,610) if all(f.filled for f in fields) else None
            return Page("form",target,fields,"canvas")
    rows = recognize(im)
    marked = [(r["text"],r["x"]+r["w"]//2,r["y"]+r["h"]//2)
              for r in rows if r["confidence"] >= .5]
    page = classify(marked,(),marked,keyboard,image=im,bars=bars,rows=rows)
    if page == UNKNOWN and not keyboard and not bars and any("asobism" in s.lower() for s,_,_ in marked):
        match = title(im)
        if match:
            return Page("title",match)
    return page


def keyboard_open(phone):
    text = phone.cmd("shell","dumpsys","input_method")
    return bool(re.search(rb"\bmInputShown=true\b",text) and
                b"packageName="+PACKAGE.encode() in text)


def stable(phone, expected, *, typing=False, timeout=80):
    deadline = time.monotonic()+timeout
    previous = None
    while time.monotonic() < deadline:
        frame = phone.observe()
        page = read_page(frame.image,keyboard_open(phone) if typing else False,typing)
        if page.kind == "rejected":
            raise ValueError("rejected")
        if page.kind in expected:
            if previous and page.matches(previous):
                return frame,page
            previous = page
        else:
            previous = None
        time.sleep(.8)
    raise TimeoutError


def tap(phone,frame,point):
    require(point)
    phone.act(dict(op="tap",x=int(point[0]*2),y=int(point[1]*2)),frame=frame)
    time.sleep(1.3)


def editor(phone,frame):
    require(keyboard_open(phone))
    im = normalize(frame.image)
    # The editor's 確定 button moves with the keyboard height. No OCR of the input.
    sample = cv.imread("/trial/offline-keyboard.png")[659:704,437:514]
    _,score,_,(x,y) = cv.minMaxLoc(cv.matchTemplate(im[615:825,390:],sample,cv.TM_CCOEFF_NORMED))
    require(score>.94)
    return (x+428,y+637)


def enter_field(phone, frame, page, idx, value, paste):
    require(len(page.fields)==2 and [f.filled for f in page.fields]==[idx==1,False])
    require(not keyboard_open(phone))
    tap(phone,frame,page.fields[idx].point)
    point = editor(phone,phone.observe())
    phone.check_game()
    paste(value)
    current = phone.observe()
    require(editor(phone,current)==point)
    tap(phone,current,point)
    frame,filled = stable(phone,{"form"},typing=True,timeout=24)
    require([f.filled for f in filled.fields]==[True,idx==1])
    return frame,filled


def transfer_and_play(phone, offer):
    report = offer.report
    report("已核對真機 720 × 1600，正在開啟 Dragon Poker。")
    if phone.foreground()!=PACKAGE:
        phone.act(dict(op="open_app",package=PACKAGE))
        time.sleep(7)
    frame,page = stable(phone,{"title","form"},timeout=105)
    if page.kind == "title":
        report("已核對遊戲標題頁，正在開啟機種変更。")
        tap(phone,frame,page.target)
        frame,page = stable(phone,{"form"},timeout=30)
    require(len(page.fields)==2 and not any(f.filled for f in page.fields))
    report("已核對空白引繼欄，正在確認輸入焦點。")
    values = offer.take()
    try:
        with clipboard(phone) as paste:
            for i in range(2):
                frame,page = enter_field(phone,frame,page,i,values[i],paste)
                values[i] = ""
    finally:
        values.clear()
    require(page.target and page.target[1] > page.fields[1].point[1])
    require(not keyboard_open(phone))
    frame,page = stable(phone,{"form"},typing=True,timeout=24)
    require(page.target and all(f.filled for f in page.fields) and page.target[1]>page.fields[1].point[1])
    Path("/trial/submission.lock").touch(exist_ok=False)
    tap(phone,frame,page.target)
    report("引繼已送出一次，正在核對遊戲回覆。")
    allowed = {"confirm","complete","home"}
    for _ in range(5):
        frame,page = stable(phone,allowed,timeout=95)
        print("game state",page.kind,"target",bool(page.target),flush=True)
        if page.kind=="home":
            break
        if page.kind=="complete":
            report("遊戲已確認引繼完成，正在核對首頁。")
        tap(phone,frame,page.start if page.kind=="title" else page.target)
        allowed = {"confirm":{"complete","home","bonus"},"complete":{"title","home","bonus"},
                   "title":{"home","bonus"},"bonus":{"home"}}[page.kind]
    require(page.kind=="home")
    identity = Identity(cv.imencode(".png",tag(frame.image))[1].tobytes())
    second = normalize(phone.observe().image)
    require(identity.owns(second) and Labels(second,recognize(second)).home())
    offer.report("已連續核對同一角色首頁，準備試刷初始草原一場。")
    return farm(phone,identity,report)


class LocalChecks:
    """No external model, no stored frames. Require independent local OCR agreement."""
    def classify_menu(self,*_):
        return None,None

    def acknowledge(self,*_):
        pass

    def observe(self,*_):
        pass

    def flush(self):
        pass

    def inspect(self,identity,context,cue,action,expected,crops):
        require(context=="grass" and cue in {"home","everyone","area","stage","depart","results","teammates"})
        require(all(c.size and c.std()>9 for c in crops))
        return None


class LocalRoute(CloudRoute):
    def probe(self,frame,runs,victory,verify,cancelled):
        super().probe(frame,runs,victory,verify,cancelled)
        if self.candidate:
            menu = self.candidate[0]
            im = normalize(frame.image)
            contrast = cv.convertScaleAbs(im,alpha=1.08,beta=0)
            reread = Labels(contrast,recognize(contrast)).play(self.quest,runs,victory)
            if not reread or reread.cue != menu.cue or reread.action != menu.action or any(
                    abs(a-b)>6 for a,b in zip(menu.target,reread.target)):
                self.candidate = None


def farm(phone,identity,report):
    args = options(1,"off")
    args.launch = args.manage = args.network_check = False
    args.identity = identity
    args.router = Router()
    args.quest_entry = CATALOGUE["grass"]
    require(args.quest_entry.stp==9)
    args.calibrated = args.visual_route = LocalRoute(LocalChecks(),identity,args.quest_entry)
    def on_event(**data):
        if data.get("page") in PAGES:
            report(PAGES[data["page"]])
        if "confirmed_cards" in data:
            print("confirmed cards",data["confirmed_cards"],"completed",data["completed"],flush=True)
    args.report = on_event
    count = asyncio.run(run_live(phone,args,threading.Event()))
    if count != 1:
        return "已引繼，未核對到一場完整結算，已停止。"
    return "初始草原已完成 1 場，ADB 已關閉。請在租期完結前處理角色轉出。"
