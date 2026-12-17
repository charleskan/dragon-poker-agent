"""Verified, one-shot V08 transfer. No field contents in OCR, subprocess argv, logs or AI."""
from hashlib import sha256
from pathlib import Path
import re
import time

import cv2 as cv
import numpy as np
from django.views.decorators.debug import sensitive_variables

from drapo.device import PACKAGE
from drapo.registration import Unrecognized, recognize
from scripts.vmos_clipboard import clipboard
from .menus import normalize
from .transfer_screen import UNKNOWN, Field, Page, classify, line, rectangles, red_ok, title_button
from .vmos_delivery import Delivery
from .vmos_panels import BUTTONS, crop, seen

# V08 4.13.0. Only public, static UI pixels. Never include either input row.
TITLE = "7a5c186fb3ef1c7b545db2a12fd4b29acb1d68e2f4a068b0eb82e9f6c03396f3"
FORM = "346329609816fdfdd258771ef421795776dff412c87895f94bde0a5c35568c18"
SUBMIT = "77ad64c629cccdc33a3c068c9a2dc6100a644fe74f8a60b821287a5eea891e67"
DONE = "a29be8ff0a2e76a192998286a52c4809ca3464a85f78dc882d80de292f8dd7bd"


def matches(im, digest, *boxes):
    return sha256(b"".join(crop(im, box).tobytes() for box in boxes)).hexdigest() == digest


def transfer_title(im):
    return matches(im, TITLE, (336, 1096, 158, 19), (493, 1091, 35, 30), (25, 600, 433, 55))



def keyboard(phone):
    details = phone.cmd("shell", "dumpsys", "input_method")
    return bool(re.search(rb"\bmInputShown=true\b", details) and b"packageName=" + PACKAGE.encode() in details)


def read_page(image, *, form_only=False):
    im = normalize(image).copy()
    bars = rectangles(im)
    if form_only and len(bars) != 2:
        return UNKNOWN
    if not bars and transfer_title(im):
        return Page("title", (411, 1106), start=BUTTONS["title"])
    if not bars and seen(im, "title"):
        point = title_button(im)
        if point:
            return Page("title", point, start=BUTTONS["title"])
    if bars:
        # Only the two known input rows on this device. Reject all other layouts.
        if len(bars) != 2 or any(abs(x-95) > 4 or abs(w-346) > 4 or abs(h-30) > 4 or abs(y-cy) > 4
                                  for (x, y, w, h, *_), cy in zip(bars, (512, 579))):
            return UNKNOWN
        for x, y, w, h, *_ in bars:
            im[y:y+h, x:x+w] = 255
        # Validate user authentication heading, instructions, both field labels
        # and cancel button independently of dynamic text or OCR of the inputs.
        if matches(im, FORM, (96, 343, 350, 110), (95, 482, 101, 28),
                   (95, 548, 101, 27), (150, 638, 100, 45)):
            fields = tuple(Field((x+w//2, y+h//2), bool(ink), False) for x, y, w, h, ink, _ in bars)
            target = None
            if all(f.filled for f in fields):
                target = (340, 660) if matches(im, SUBMIT, (290, 634, 99, 53)) else red_ok(im, 610)
            return Page("form", target, fields, "canvas")
    rows = recognize(im)
    labels = [(r["text"], r["x"] + r["w"]//2, r["y"] + r["h"]//2)
              for r in rows if r["confidence"] >= .5]
    return classify(labels, (), labels, False, image=im, bars=bars, rows=rows)


def editor(phone, frame):
    """Locate the IME editor's 確定 control without reading the editor text."""
    if not keyboard(phone):
        raise Unrecognized("未確認遊戲輸入焦點，沒有貼上資料。")
    im = normalize(frame.image)
    # Never send an editor image to the generic screen reader. Only the
    # rightmost confirmation control is eligible for local label verification.
    for y in range(615, 781):
        if matches(im, DONE, (437, y, 77, 45)):
            return 475, y + 22
    roi = im[615:825, 430:520]
    points = []
    for mask in (cv.inRange(roi, (157,)*3, (255,)*3), cv.inRange(roi, (0,)*3, (90,)*3)):
        contours = cv.findContours(cv.morphologyEx(mask, cv.MORPH_CLOSE, np.ones((4, 9), np.uint8)),
                                   cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)[0]
        for c in contours:
            x, y, w, h = cv.boundingRect(c)
            if 22 <= w <= 72 and 12 <= h <= 34 and 14 <= x+w//2 <= 73:
                patch = 255-mask[max(0, y-3):y+h+3, max(0, x-3):x+w+3]
                if line(patch, "jpn") == "確定":
                    points.append((430+x+w//2, 615+y+h//2))
    if len(points) != 1:
        raise Unrecognized("未能核對遊戲輸入確認鍵，已停止自動引繼。")
    return points[0]


class Transfer:
    def __init__(self, visit):
        self.visit = visit
        self.phone = visit.phone
        runner = visit.runner
        self.delivery = (visit.rental if runner.tenant.pool and
                         (runner.tenant.pool["bound"] or runner.tenant.pool.get("saved"))
                         else Delivery(runner.tenant, runner.job_id, runner.execution))

    def stable(self, expected, seconds, *, form_only=False):
        until = time.monotonic() + seconds
        last = unknown = None
        public_title = "title" in expected and not form_only
        while time.monotonic() < until:
            self.visit.check()
            if keyboard(self.phone):
                raise Unrecognized("遊戲輸入欄正在使用，已停止讀取。")
            frame = self.visit.capture()
            page = read_page(frame.image, form_only=form_only)
            if page.kind != "unknown" and (log := getattr(self.visit.runner, "screen_log", None)):
                log.known()
            if page.kind in ("rejected", "blocked"):
                raise Unrecognized("未能核對遊戲引繼，沒有重送。")
            # Only the initial public title can be resolved remotely. Never
            # propose a transfer, enter data or judge an outcome from the model.
            if page.kind not in ("title", "unknown"):
                public_title = False
            if public_title and page == UNKNOWN:
                frame, state = self.visit.login_state(frame, unknown, until, before_transfer=True)
                if state.kind == "transfer":
                    return frame, Page("title", state.target, source=state.source)
                unknown = frame if state.kind == "unknown" else None
            else:
                unknown = None
            if page.kind in expected:
                if last and page.matches(last):
                    return frame, page
                last = page
            else:
                last = None
            self.visit.pause(.8)
        raise Unrecognized("未能核對遊戲引繼頁，請在 VMOSCloud 查看原機。")

    @sensitive_variables()
    def enter(self, values):
        frame, page = self.stable({"form"}, 20, form_only=True)
        if len(page.fields) != 2 or any(f.filled for f in page.fields):
            raise Unrecognized("欄位已變更，沒有貼上資料。")
        with clipboard(self.phone, Path("/app/scrcpy-server")) as paste:
            for i in range(2):
                self.delivery.check()
                self.visit.tap(frame, page.fields[i].point)
                point = editor(self.phone, self.visit.capture())
                self.phone.check_game()
                self.delivery.check()
                self.visit.check()
                paste(values[i])
                values[i] = ""
                frame = self.visit.capture()
                if editor(self.phone, frame) != point:
                    raise Unrecognized("確認按鈕已變更，沒有繼續。")
                self.visit.tap(frame, point)
                frame, page = self.stable({"form"}, 24, form_only=True)
                if [f.filled for f in page.fields] != [True, i == 1]:
                    raise Unrecognized("未能核對貼上結果，沒有提交。")

    @sensitive_variables()
    def run(self):
        visit = self.visit
        self.delivery.check()
        visit.update("正在核對遊戲標題頁與兩個空白引繼欄。", phase="transfer")
        frame, page = self.stable({"title", "form"}, 80)
        if page.kind == "title":
            visit.login_tap(frame, page, transfer_check=self.delivery.check)
            _, page = self.stable({"form"}, 35, form_only=True)
        if len(page.fields) != 2 or any(f.filled for f in page.fields):
            raise Unrecognized("引繼欄並非空白，已停止。")

        def ready():
            visit.runner.current["transferStep"] = "input"
            visit.update("請在本頁加密提交本次遊戲引繼資料。", phase="transfer")

        values = self.delivery.receive(min(time.monotonic()+600, visit.args.vmos_until), visit.pause, ready)
        try:
            if (visit.runner.tenant.pool and not visit.runner.tenant.pool["bound"]
                    and not visit.runner.tenant.pool.get("saved")):
                from .pool_secret import seal
                visit.runner.pool_secret = seal(visit.runner.tenant, values, visit.runner.job_id)
            visit.runner.current["transferStep"] = "sending"
            visit.update("正在專屬 VMOS 手機上核對並貼上，請勿同時操作手機。", phase="transfer")
            self.enter(values)
        finally:
            values.clear()
        frame, page = self.stable({"form"}, 24, form_only=True)
        if (len(page.fields) != 2 or not all(f.filled for f in page.fields)
                or not page.target or page.target[1] <= page.fields[-1].point[1]):
            raise Unrecognized("未能核對遊戲確認按鈕，沒有提交。")
        self.delivery.check()
        visit.rental.update(transfer_sent=True, event="向日版遊戲送出一次 VMOS 引繼")
        visit.tap(frame, page.target)
        visit.update("已向遊戲送出一次，正在核對結果。", phase="transfer")
        frame, page = self.stable({"confirm", "complete"}, 65)
        if page.kind == "confirm":
            visit.rental.update()
            visit.tap(frame, page.target)
            frame, page = self.stable({"complete"}, 65)
        if page.kind != "complete" or not page.target:
            raise Unrecognized("未能核對遊戲引繼完成提示，沒有確認。")
        visit.rental.update()
        visit.tap(frame, page.target)
        visit.rental.update(transfer_confirmed=True, event="遊戲確認引繼完成")
        visit.runner.current.pop("transferStep", None)
        visit.update("遊戲已確認引繼完成，正在核對原機首頁。", phase="login")
