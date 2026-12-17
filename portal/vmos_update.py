"""One verified, free Play Store update on a restored pool handset."""
import re
from xml.etree import ElementTree

from drapo.device import PACKAGE
from drapo.registration import Unrecognized
from .vmos_transfer import matches

MARKET = "com.android.vending"
PROMPT = "9ff3fbc97eecab4afead728f0839b6ee820ce9ba9b2d42233456dab018acb210"
BLOCKED = "遊戲需要更新，未能核對原機的 Google Play 更新按鈕或版本，已停止。"


def mandatory_update(im):
    # Fixed Japanese update heading, Google Play logo, and current version row.
    return matches(im, PROMPT, (56, 148, 428, 110), (110, 451, 320, 106), (135, 584, 270, 32))


def ensure(ok):
    if not ok:
        raise Unrecognized(BLOCKED)


def version(phone):
    match = re.search(rb"\bversionName=(\d+\.\d+\.\d+)\s", phone.cmd("shell", "dumpsys", "package", PACKAGE))
    ensure(match)
    return match[1]


def verified_listing(data):
    """Read only the expected listing. Ignore duplicate accessibility labels on one control."""
    try:
        doc = ElementTree.fromstring(data.split(b"</hierarchy>")[0].strip() + b"</hierarchy>")
    except ElementTree.ParseError:
        return False
    title = author = False
    buttons = set()
    for node in doc.iter("node"):
        if node.get("package") != MARKET:
            continue
        if node.get("password") == "true" or node.get("class", "").endswith("EditText"):
            return False
        box = node.get("bounds")
        for key in ("text", "content-desc"):
            label = node.get(key, "").strip()
            if label in {"購入", "ログイン", "支払い", "お支払い方法を追加", "Sign in", "Buy"}:
                return False
            if box == "[243,209][675,288]" and label == "ドラゴンポーカー":
                title = True
            if box == "[243,262][366,338]" and re.fullmatch(r"ASOBISM[ ,.]*(?:Inc[.]?)?|アソビズム", label, re.I):
                author = True
            if label == "更新" and node.get("enabled") == "true":
                buttons.add(box)
    return title and author and buttons == {"[502,436][564,481]"}


def update_game(visit):
    phone, lease = visit.phone, visit.rental.lease
    ensure(visit.rental.t.pool and lease.get("restored") and lease.get("transfer_confirmed")
           and not lease.get("play_update_sent") and visit.runner.vmos_download
           and phone.size == (720, 1600) and version(phone) == b"4.13.0")
    visit.rental.update()
    visit.update("遊戲要求更新，正在核對 Google Play 的日版 Dragon Poker。", phase="download")
    visit.check()
    phone.check_game()
    phone.cmd("shell", "am", "start", "-a", "android.intent.action.VIEW", "-d",
              "market://details?id=" + PACKAGE, "-p", MARKET)
    visit.pause(7)
    for _ in range(2):
        phone.pin()
        ensure(phone.foreground() == MARKET)
        ensure(verified_listing(phone.cmd("exec-out", "uiautomator", "dump", "/dev/tty")))
        visit.check()
    visit.rental.update(play_update_sent=True, event="已核對 Google Play 免費更新按鈕")
    phone.pin()
    ensure(phone.foreground() == MARKET)
    visit.check()
    phone.cmd("shell", "input", "tap", "533", "458")
    for _ in range(46):
        visit.pause(5)
        phone.pin()
        if version(phone) != b"4.13.0":
            break
    visit.pause(5)
    visit.rental.update()
    ensure(version(phone) == b"4.14.0")
    foreground = phone.foreground()
    ensure(foreground in (MARKET, PACKAGE))
    if foreground == MARKET:
        visit.check()
        phone.act(dict(op="open_app", package=PACKAGE))
    visit.sequence = None
    visit.update("已更新至 4.14.0，正在返回已引繼的遊戲。", phase="login")
    visit.pause(10)
