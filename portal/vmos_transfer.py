from contextlib import suppress
from hashlib import sha256
from pathlib import Path
import re
import subprocess
import time
from xml.etree import ElementTree

import cv2 as cv
import numpy as np
from django.views.decorators.debug import sensitive_variables

from drapo.device import PACKAGE
from drapo.registration import Unrecognized, clean, recognize
from scripts.vmos_clipboard import clipboard
from .menus import normalize
from .transfer_screen import (BLOCKED, COMPLETE, OPERATOR_RECHECK, TRANSFER_CHECKS, TRANSFER_PROBES, UNKNOWN, Field,
                              Page, classify, line, rectangles, red_ok, reject, title_button)
from .vmos_delivery import Delivery
from .vmos_panels import BUTTONS, crop, seen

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


@sensitive_variables()
def _native_checks(raw):
    invalid = {"native_valid": False}
    if type(raw) is not bytes or len(raw) > 131072 or b"<!" in raw or b"\0" in raw:
        return invalid
    text, end, tail = raw.strip().partition(b"</hierarchy>")
    if not end or tail.strip() not in (b"", b"UI hierchary dumped to: /dev/tty", b"UI hierarchy dumped to: /dev/tty"):
        return invalid
    try:
        root = ElementTree.fromstring((text + end).decode("utf-8"))
    except (UnicodeError, ElementTree.ParseError):
        return invalid
    nodes = list(root.iter())[1:]
    if root.tag != "hierarchy" or not 1 <= len(nodes) <= 500:
        return invalid
    visible = []
    for node in nodes:
        kind = node.get("class")
        if (node.tag != "node" or node.get("package") != PACKAGE or not kind
                or node.get("password") != "false" or node.get("editable", "false") != "false"
                or re.search("EditText|AutoCompleteTextView|InputMethod|Keyboard", kind, re.I)):
            return invalid
        if node.get("visible-to-user", "true") == "true":
            visible.append(node)
    labels = [clean(n.get("text", "")) for n in visible]
    ok = [n for n in visible if n.get("text") == "OK"]
    return dict(native_valid=True, native_surface=any(n.get("class") == "android.view.SurfaceView" for n in visible),
                native_text=any(labels),
                native_complete=sum(bool(COMPLETE.fullmatch(re.sub("[。!]$", "", s))) for s in labels) == 1,
                native_ok=len(ok) == 1 and all(ok[0].get(k) == "true" for k in ("clickable", "enabled")))


def read_page(image, *, form_only=False, submitted=False, probe=None):
    im = normalize(image).copy()
    bars = rectangles(im)
    if submitted and bars:
        return reject(probe, "fields", UNKNOWN)
    if form_only and len(bars) != 2:
        return UNKNOWN
    if not submitted and not bars and transfer_title(im):
        return Page("title", (411, 1106), start=BUTTONS["title"])
    if not submitted and not bars and seen(im, "title"):
        point = title_button(im)
        if point:
            return Page("title", point, start=BUTTONS["title"])
    if bars:
        if len(bars) != 2 or any(abs(x-95) > 4 or abs(w-346) > 4 or abs(h-30) > 4 or abs(y-cy) > 4
                                  for (x, y, w, h, *_), cy in zip(bars, (512, 579))):
            return UNKNOWN
        for x, y, w, h, *_ in bars:
            im[y:y+h, x:x+w] = 255
        if matches(im, FORM, (96, 343, 350, 110), (95, 482, 101, 28),
                   (95, 548, 101, 27), (150, 638, 100, 45)):
            fields = tuple(Field((x+w//2, y+h//2), bool(ink), False) for x, y, w, h, ink, _ in bars)
            target = None
            if all(f.filled for f in fields):
                target = (340, 660) if matches(im, SUBMIT, (290, 634, 99, 53)) else red_ok(im, 610)
            return Page("form", target, fields, "canvas")
    rows = recognize(im, mark_words=True) if submitted and probe is not None else recognize(im)
    labels = [(r["text"], r["x"] + r["w"]//2, r["y"] + r["h"]//2)
              for r in rows if r["confidence"] >= .5]
    return classify(labels, (), labels, False, image=im, bars=bars, rows=rows, submitted=submitted, probe=probe)


def editor(phone, frame):
    if not keyboard(phone):
        raise Unrecognized("未確認遊戲輸入焦點，沒有貼上資料。")
    im = normalize(frame.image)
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
        self.delivery = (visit.rental if runner.tenant.pool
                         else Delivery(runner.tenant, runner.job_id, runner.execution))

    @sensitive_variables()
    def _observe_native(self, until):
        from scripts.vmos_android import V08

        visit, phone = self.visit, self.phone
        runner, rental = visit.runner, visit.rental
        if (type(phone) is not V08 or runner.action != "sync" or not runner.recheck_transfer
                or not runner.same_slot or runner.vmos_transfer is not False or runner.vmos_download is not True
                or getattr(runner, "recheck_home", False) is True or rental.just_restored):
            return {}

        def current(reserve):
            visit.check()
            if time.monotonic() + reserve >= min(until, phone.deadline, visit.args.vmos_until):
                return False
            rental.update()
            lease = rental.lease
            if (visit.phone is not phone or phone.screen_log is not None or not rental.t.device
                    or lease.get("assigned") != rental.t.device
                    or lease.get("order") != "dp" + runner.same_slot.replace("-", "")
                    or lease.get("restored") is not True or lease.get("transfer_sent") is not True
                    or any(lease.get(k) for k in ("imported", "verified", "transfer_confirmed",
                                                 "transfer_ack_sent", "download_sent"))):
                return False
            phone.check_game()
            if keyboard(phone):
                return False
            visit.check()
            return time.monotonic() + reserve < min(until, phone.deadline, visit.args.vmos_until)

        if not current(32):
            return {}
        raw = phone.cmd("shell", "-tt", "uiautomator", "dump", "/dev/tty")
        return _native_checks(raw) if current(0) else {}

    def stable(self, expected, seconds, *, form_only=False, probe=None):
        until = time.monotonic() + seconds
        last = unknown = missing_panel = None
        public_title = "title" in expected and not form_only
        submitted = "complete" in expected
        while time.monotonic() < until:
            self.visit.check()
            if keyboard(self.phone):
                if probe is not None:
                    probe["reason"] = "keyboard"
                raise Unrecognized("遊戲輸入欄正在使用，已停止讀取。")
            frame = self.visit.capture()
            if probe is not None:
                probe.pop("reason", None)
                probe.pop("missing_phrase", None)
                checks = probe.pop("checks", None)
                if type(checks) is dict and checks:
                    probe["previous_checks"] = checks
            try:
                page = read_page(frame.image, form_only=form_only, submitted=submitted, probe=probe)
            except (Unrecognized, subprocess.SubprocessError, OSError) as exc:
                if probe is None:
                    raise
                timeout = isinstance(exc, subprocess.TimeoutExpired) or isinstance(exc.__cause__, subprocess.TimeoutExpired)
                probe["reason"] = "ocr_timeout" if timeout else "ocr_error"
                raise Unrecognized("無法辨認畫面，請核對文字辨認程式。") from None
            if not submitted and page.kind != "unknown" and (log := getattr(self.visit.runner, "screen_log", None)):
                log.known()
            if page.kind in ("rejected", "blocked"):
                if (submitted and page is BLOCKED and probe is not None and probe.get("reason") == "panel_crossing"
                        and probe.get("checks", {}).get("body_phrase") is True):
                    with suppress(Exception):
                        probe["checks"].update(self._observe_native(until))
                raise Unrecognized("未能核對遊戲引繼，沒有重送。")
            if probe is not None and page == UNKNOWN and probe.get("missing_phrase") is True:
                last = None
                probe.pop("previous_checks", None)
                missing_panel = probe.pop("checks", {}).get("panel")
            if probe is not None and last and not page.matches(last):
                probe["pair"] = False
                probe["reason"] = ("panel_mismatch" if page.kind == "complete"
                                   and page.completion_panel != last.completion_panel else "pair_mismatch")
                raise Unrecognized("未能核對遊戲引繼完成提示，沒有確認。")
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
                    if probe is not None:
                        probe["pair"] = True
                        probe["until"] = until
                    return frame, page
                last = page
            else:
                last = None
            self.visit.pause(.8)
        if probe is not None:
            probe.setdefault("reason", "pair_mismatch" if last else "no_completion")
            if probe.get("missing_phrase") is True and type(missing_panel) is bool:
                probe["checks"] = {"panel": missing_panel}
        raise Unrecognized("未能核對遊戲引繼頁，請在 VMOSCloud 查看原機。")

    def acknowledge_complete(self, frame, page, *, probe=None):
        visit = self.visit
        if page.kind != "complete" or not page.target or not page.completion:
            raise Unrecognized("未能核對遊戲引繼完成提示，沒有確認。")
        if keyboard(self.phone):
            if probe is not None:
                probe["reason"] = "keyboard"
            raise Unrecognized("遊戲輸入欄正在使用，已停止讀取。")
        if probe is not None:
            if len(page.completion_box) != 4 or page.completion_box[:2] != page.target:
                probe["reason"] = "button_shape"
                raise Unrecognized("未能核對遊戲引繼完成提示，沒有確認。")
            try:
                visit.check_frame(frame)
                if time.monotonic() >= probe["until"]:
                    raise Unrecognized("未能核對遊戲引繼頁，請在 VMOSCloud 查看原機。")
            except Unrecognized:
                probe["fresh"] = False
                raise
            probe["fresh"] = True
        visit.rental.update(transfer_ack_sent=True, event="準備確認一次已核對的遊戲引繼完成提示")
        visit.tap(frame, page.target)
        visit.rental.update(transfer_confirmed=True, event="遊戲確認引繼完成")

    def resume_complete(self):
        lease = self.visit.rental.lease
        if (self.phone.screen_log is not None or lease.get("restored") is not True
                or lease.get("transfer_sent") is not True
                or any(lease.get(k) for k in ("imported", "verified", "transfer_confirmed", "transfer_ack_sent"))):
            raise Unrecognized("不能接續引繼完成核對，沒有操作。")
        self.visit.rental.update()
        self.visit.update("正在核對原機的引繼完成提示，不會重送。", phase="transfer")
        probe = {}
        if type(getattr(self.visit.runner, "operator_receipt", None)) is dict:
            probe["operator"] = OPERATOR_RECHECK
        try:
            pair = self.stable({"complete"}, 65, probe=probe)
            self.acknowledge_complete(*pair, probe=probe)
        except Unrecognized:
            reason = probe.get("reason")
            if not self.visit.rental.lease.get("transfer_ack_sent"):
                current = self.visit.runner.current
                if type(reason) is str and reason in TRANSFER_PROBES:
                    current["transfer_probe"] = reason
                rows = []
                for key in ("previous_checks", "checks"):
                    data = probe.get(key)
                    if type(data) is not dict:
                        continue
                    row = {k: data[k] for k in TRANSFER_CHECKS if type(data.get(k)) is bool}
                    if not row:
                        continue
                    if key == "checks":
                        row.update({k: probe[k] for k in ("pair", "fresh") if type(probe.get(k)) is bool})
                    rows.append(row)
                if rows:
                    current["transfer_checks"] = rows
            raise
        self.visit.update("遊戲已確認引繼完成，正在核對原機首頁。", phase="login")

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
        log = getattr(self.phone, "screen_log", None)
        if log:
            log.remember(None)
            self.phone.screen_log = None
        if len(page.fields) != 2 or any(f.filled for f in page.fields):
            raise Unrecognized("引繼欄並非空白，已停止。")

        def ready():
            visit.runner.current["transferStep"] = "input"
            visit.update("請在本頁加密提交本次遊戲引繼資料。", phase="transfer")

        values = self.delivery.receive(min(time.monotonic()+600, visit.args.vmos_until), visit.pause, ready)
        try:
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
        self.acknowledge_complete(frame, page)
        if log:
            self.phone.screen_log = log
        visit.runner.current.pop("transferStep", None)
        visit.update("遊戲已確認引繼完成，正在核對原機首頁。", phase="login")
