"""Recover a transferred V08 on the device that already holds the character.

This module has no provisioning, credential or transfer operations. Only the
reviewed 923 MB game-data prompt can authorize a download in this local trial.
"""
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import time

import cv2 as cv
import numpy as np

from drapo.device import Frame, PACKAGE
from drapo.registration import Unrecognized
from portal.identity import Identity, tag
from portal.menus import normalize
from portal.transfer_screen import Page, UNKNOWN, rectangles
from portal.update import BOXES, PROGRESS_BOXES, download_error, download_progress, match
from scripts.vmos_trial import require


SAMPLE = Path("/run/drapo-download-923.png")
SAMPLE_SHA = "d2a902889aacbfcef8a65e7cab52621490b54daeff9fcd4c25220bf6bc28aa7e"
V08_PANEL_SHA = "60ba619f12bb073df25ae7afb6a277b7fafc6d73ea4bd007a34680da4b52b0a1"
DAILY = Path("private/quests/login/daily.jpg")
DAILY_SHA = "7bef01eb36556c1e589c6cd465a33cb7e3d83964a57c7380cb7a7ebaf2cb08de"
BONUS_BOXES = ((305, 706, 184, 31), (44, 131, 449, 47), (160, 206, 143, 31))
REWARD_SHA = "f083553ec89b429ad7fae2fc42ad2dbee6cc3932e5197e1717ce47aca3e988e2"
REWARD_BOXES = ((73, 318, 390, 61), (155, 416, 206, 92), (155, 518, 201, 90),
                (149, 659, 235, 83))
TICKET_SHA = "8f64a8427ad70d43fe05685c739f77429ea836510021319a1a6febfe5d6a4a92"
TICKET_BOXES = ((80, 414, 379, 25), (90, 360, 345, 48), (155, 464, 241, 86),
                (251, 521, 47, 26), (150, 607, 231, 83))
NOTICE_SHA = "f24b3316f5edf85dab4a0e23f18fbca92502a815029a5d392aedfc9c37c4e736"
NOTICE_BOXES = ((118, 290, 291, 111), (120, 567, 277, 129), (473, 252, 42, 41))
REMINDER_SHA = "a1e5321d18bddd1e8d99b136792d5cd0d268ad9e94e3b705ee97faeebfa99a11"
REMINDER_BOXES = ((180, 419, 178, 23), (138, 458, 267, 88), (219, 555, 108, 51))
# Anchor the message, header and both buttons together. Match the description,
# the three individual digits and the unit at exactly the same offset.
PROMPT = tuple(BOXES[i] for i in (0, 1, 3, 5))
SIZE = ((180, 557, 184, 34), (295, 560, 12, 26), (306, 560, 12, 26),
        (317, 560, 12, 26), (329, 560, 28, 26))


@lru_cache(maxsize=2)
def reference(path):
    data = path.read_bytes()
    digest = sha256(data).hexdigest()
    require(digest in (SAMPLE_SHA, V08_PANEL_SHA))
    gray = cv.cvtColor(cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR), cv.COLOR_BGR2GRAY)
    if digest == V08_PANEL_SHA:
        # Verified V08 crop of the normalized screen. The dialog is 17 px lower.
        require(gray.shape == (560, 500))
        left, top, shift = 20, 260, 17
    else:
        require(gray.shape == (1200, 540))
        left, top, shift = 0, 0, 0
    return shift, tuple(gray[y+shift-top:y+shift-top+h, x-left:x-left+w]
                        for x, y, w, h in PROMPT + SIZE)


def download_prompt(im, sample):
    """Return a tap only for the pinned, undimmed, exact-size dialog."""
    shift, patches = sample
    im = im[shift:]
    offset = match(im, PROMPT, patches[:len(PROMPT)])
    if offset is None:
        return None
    dx, dy = offset
    ok = im[630+dy:650+dy, 303+dx:398+dx].astype("int16")
    cancel = im[630+dy:650+dy, 131+dx:231+dx].astype("int16")
    if (((ok[:, :, 2] - ok[:, :, 0]) > 60).mean() < .2 or
            ((cancel[:, :, 0] - cancel[:, :, 2]) > 60).mean() < .2 or
            match(im, PROMPT + SIZE, patches) != offset):
        raise Unrecognized("下載提示與已核對的 923 MB 畫面不符，沒有按確認。")
    return Page("download", (350 + dx, 630 + dy + shift))


def once(path, message):
    # A lost acknowledgement must not turn a restart into a second action.
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        raise Unrecognized(message) from None


class OneRun:
    """Fence the stream's sole departure after the STP and stage checks."""

    def __init__(self, state):
        self.path = state / "grass.lock"
        self.funded = self.selected = self.departed = False

    def before(self, name, image):
        # The stream calls snapshot just before sending the validated input.
        # It also calls it when observing the return menu, without tapping.
        if name == "depart":
            require(self.funded and self.selected and not self.departed)
            once(self.path, "這部手機已有試刷紀錄，未再次進入關卡。")
            self.departed = True
        elif not self.departed:
            require(not self.path.exists() and not self.selected)
            if name == "stage":
                require(self.funded)

    def event(self, data):
        if "stamina" in data:
            self.funded = type(data["stamina"]) is int and data["stamina"] >= 9
        if data.get("page") == "stage" and data.get("sent") is True:
            self.selected = True


@lru_cache(maxsize=1)
def bonus_reference(path):
    data = path.read_bytes()
    require(sha256(data).hexdigest() == DAILY_SHA)
    gray = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_GRAYSCALE)
    return tuple(gray[y:y+h, x:x+w] for x, y, w, h in BONUS_BOXES)


def daily_bonus(im, path=DAILY):
    if not path.is_file():
        return None
    # V08's "Tap Screen" label and both independent headings move together.
    reference = bonus_reference(path)
    offset = match(im[9:], BONUS_BOXES, reference)
    if offset:
        dx, dy = offset
        return Page("bonus", (397 + dx, 730 + dy))
    if match(im[9:], BONUS_BOXES[1:], reference[1:]):
        # The prompt blinks. Wait for a bright pair, without OCR or a tap.
        return UNKNOWN


@lru_cache(maxsize=4)
def reward_reference(path, digest, boxes):
    data = path.read_bytes()
    require(sha256(data).hexdigest() == digest)
    gray = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_GRAYSCALE)
    return tuple(gray[y:y+h, x:x+w] for x, y, w, h in boxes)


def login_reward(im, state):
    # Known free panels only. Match the heading, quantities and 受け取る.
    for name, kind, digest, boxes, top in (
        ("after-bonus.png", "login_reward", REWARD_SHA, REWARD_BOXES, 100),
        ("after-reward.png", "ticket", TICKET_SHA, TICKET_BOXES, 101),
        ("after-ticket.png", "collab_close", NOTICE_SHA, NOTICE_BOXES, 101),
        ("after-collab.png", "reminder_close", REMINDER_SHA, REMINDER_BOXES, 101),
    ):
        path = state / name
        if not path.is_file():
            continue
        offset = match(im[top:], boxes, reward_reference(path, digest, boxes))
        if offset:
            dx, dy = offset
            x, y, w, h = boxes[-1]
            return Page(kind, (x + w//2 + dx, y + h//2 + dy + top))


def progress(screen):
    percent = download_progress(screen)
    if percent is not None:
        return percent
    # V08 uses different insets above and below the loading art. Map only the
    # three reference bands and the progress bar, never an input coordinate.
    im = screen.image
    aligned = np.zeros_like(im)
    for (_, y, _, h), dy in zip(PROGRESS_BOXES, (26, 28, 20)):
        aligned[y-3:y+h+3] = im[y-3+dy:y+h+3+dy]
    aligned[1074:1082] = im[1102:1110]
    return download_progress(Frame(aligned, screen.package, screen.width, screen.height, screen.seq))


def home_identity(first, second):
    image = normalize(first.image)
    label = tag(image)
    require((label > 160).sum() >= 45)
    identity = Identity(cv.imencode(".png", label)[1].tobytes())
    require(identity.owns(normalize(second.image)))
    return identity


def reach_home(phone, state, report, read_page, *, patches, timeout=1200, profile=None):
    """Resume only from an already completed transfer. No arbitrary OK or retry."""
    from scripts.vmos_handoff import RECEIPT, receipt
    handoff = (state / RECEIPT).exists()
    if handoff:
        receipt(state)
    else:
        require((state / "submission.lock").is_file())
    require(not (state / "grass.lock").exists())
    end = time.monotonic() + timeout
    previous = None
    last_seq = -1
    seen = set()
    last_progress = time.monotonic()
    highest = reported = -1
    loading = (state / "download.lock").exists()
    while time.monotonic() < end:
        started = time.monotonic()
        frame = phone.observe()
        require(frame.package == PACKAGE and (frame.width, frame.height) == (1080, 2400)
                and frame.image.shape in ((1600, 720, 3), (1200, 540, 3))
                and type(frame.seq) is int and frame.seq > last_seq)
        last_seq = frame.seq
        im = normalize(frame.image)
        screen = Frame(im, PACKAGE, 1080, 2400, frame.seq)
        if download_error(screen):
            raise Unrecognized("遊戲回報資料下載失敗，已停止，沒有重送。")
        page = download_prompt(im, patches)
        if handoff and not loading and not page:
            raise Unrecognized("跨機接手時未能核對原本的 923 MB 提示，沒有操作。")
        percent = progress(screen) if page is None else None
        now = time.monotonic()
        if percent is not None and percent > highest:
            loading = True
            highest = percent
            last_progress = now
            if reported < 0 or highest >= reported + 5:
                report(f"正在下載遊戲資料，畫面進度約 {highest}%。")
                reported = highest
        if now - last_progress > (180 if loading else 100):
            raise Unrecognized("下載或登入進度停滯，請先核對原機。")
        if percent is not None:
            previous = None
            time.sleep(3)
            continue
        if rectangles(im):
            raise Unrecognized("引繼後出現輸入欄，已停止，沒有讀取或填寫資料。")
        if page is None:
            page = daily_bonus(im) or login_reward(im, state)
            if page is None and profile:
                page = profile.lobby(im)
            if page is None:
                page = read_page(im)
                if profile and page.kind not in ("unknown", "title"):
                    raise Unrecognized("未能核對遊戲首頁，沒有送出操作。")
        if page.kind not in ("unknown", "title", "download", "bonus", "login_reward", "ticket",
                             "collab_close", "reminder_close", "clear_notice", "home"):
            raise Unrecognized("畫面不在引繼後的允許流程中，沒有送出操作。")
        if page.kind == "unknown" or (page.kind == "title" and not page.start):
            previous = None
            time.sleep(2)
            continue
        if previous is None or not page.matches(previous[1]):
            previous = frame, page
            time.sleep(.8)
            continue
        require(time.monotonic() < end and time.monotonic() - started < 10)
        if page.kind == "home":
            identity = (profile.checkpoint(previous[0], frame) if profile
                        else home_identity(previous[0], frame))
            phone.check_game()
            return identity
        if page.kind in seen:
            raise Unrecognized("同一個提示仍在畫面上，沒有重複點擊。")
        point = page.start if page.kind == "title" else page.target
        require(point is not None)
        if page.kind == "title":
            require(175 <= point[0] <= 365 and 500 <= point[1] <= 710)
        phone.check_game()
        if page.kind == "download":
            if loading:
                raise Unrecognized("已有下載紀錄，沒有再次按確認。")
            once(state / "download.lock", "已嘗試下載，沒有再次按確認。")
            loading = True
            report("已核對 923 MB 下載提示，正在確認一次。")
        elif page.kind == "title":
            report("已核對遊戲標題，只按開始，不開啟引繼。")
        elif page.kind == "login_reward":
            once(state / "reward.lock", "已處理免費登入獎勵，沒有再次點擊。")
            report("已核對 1000 キーン及 100 PP 免費登入獎勵。")
        elif page.kind == "ticket":
            once(state / "ticket.lock", "已處理登入贈券，沒有再次點擊。")
            report("已核對 8 張免費登入贈券。")
        elif page.kind == "collab_close":
            once(state / "collab.lock", "已關閉活動公告，沒有再次點擊。")
            report("已核對合作活動公告，只按右上角關閉。")
        elif page.kind == "reminder_close":
            once(state / "reminder.lock", "已關閉遊戲提醒，沒有再次點擊。")
            report("已核對密碼安全提醒，只按「閉じる」，不更改帳號設定。")
        elif page.kind == "clear_notice":
            once(state / "notice.lock", "已關閉活動達標通知，沒有再次點擊。")
            report("已核對活動達標通知，只按「閉じる」。")
        else:
            once(state / "daily.lock", "已處理登入獎勵，沒有再次點擊。")
            report("已核對登入獎勵畫面。")
        seen.add(page.kind)
        ack = phone.act(dict(op="tap", x=2 * int(point[0]), y=2 * int(point[1])), frame=frame)
        require(isinstance(ack, dict) and type(ack.get("seq")) is int and ack["seq"] > frame.seq)
        previous = None
        last_progress = time.monotonic()
        time.sleep(3)
    raise Unrecognized("未能在時限內核對遊戲首頁，已停止。")
