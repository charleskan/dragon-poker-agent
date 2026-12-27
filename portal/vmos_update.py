import re

import cv2 as cv
from django.db import transaction

from drapo.device import PACKAGE
from drapo.registration import Unrecognized, recognize
from . import dispatch
from .master_provider import valid_version
from .models import Audit, MasterImage
from .transfer_screen import rectangles
from .vmos_access import lease_current
from .vmos_panels import seen
from .vmos_transfer import matches, transfer_title


PROMPT = "9ff3fbc97eecab4afead728f0839b6ee820ce9ba9b2d42233456dab018acb210"
UNKNOWN_VERSION = "未能核對手機上的 Dragon Poker 版本，已停止操作。"


class UpdateRequired(Unrecognized):
    pass


def installed_version(phone):
    phone.pin()
    data = phone.cmd("shell", "dumpsys", "package", PACKAGE)
    names = re.findall(rb"(?m)^\s*versionName=([0-9.]+)\s*$", data)
    codes = re.findall(rb"(?m)^\s*versionCode=([1-9][0-9]{0,9})(?=\s|$)", data)
    if len(names) != 1 or len(codes) != 1:
        raise Unrecognized(UNKNOWN_VERSION)
    version = names[0].decode("ascii"), int(codes[0])
    if not valid_version(*version):
        raise Unrecognized(UNKNOWN_VERSION)
    return version


def mandatory_update(im):
    if im.shape[:2] != (1200, 540) or rectangles(im):
        return False
    if matches(im, PROMPT, (56, 148, 428, 110), (110, 451, 320, 106), (135, 584, 270, 32)):
        return True
    try:
        heading = "".join(row["text"] for row in recognize(im[128:318, 36:504]))
        if not re.search(r"(?:アップデート|バージョンアップ|更新)(?:が必要|が必須|してください|をお願いします|を行って)", heading):
            return False
        store = "".join(row["text"] for row in recognize(im[443:564, 96:444]))
        return bool(re.search(r"GooglePlay", store, re.I))
    except Unrecognized:
        return False


@transaction.atomic
def suspend(rental, version, *, stale_restore=False):
    from .master import _current
    row = dispatch.lock()
    lease = rental.lease
    if (not rental.t.pool or lease.get("imported") or not lease.get("restored")
            or not lease.get("batch") or not rental.t.device or rental.t.device != lease.get("assigned")
            or not valid_version(*version)):
        return False
    if (not stale_restore and not rental.just_restored and lease.get("verified") is True
            and rental.t.pool.get("bound") and lease_current(rental.t)):
        rental.update(installed_code=version[1])
    else:
        rental.update()
    image, _ = MasterImage.objects.select_for_update().get_or_create(pk=1)
    active = _current(image.current)
    same_image = lease.get("template") == active["template"]
    if stale_restore:
        if not (same_image and rental.just_restored and not lease.get("transfer_sent")
                and version[1] < active.get("version_code", 0)):
            return False
    elif "version_code" in active:
        if version != (active["game_version"], active["version_code"]):
            return False
    elif not same_image:
        return False
    if not image.update_required:
        image.update_required, image.blocked_version = True, version[1]
        image.revision += 1
        image.save(update_fields=["update_required", "blocked_version", "revision", "updated"])
        dispatch._clear_catalogue(row)
        reason = "還原後遊戲版本低於母機紀錄" if stale_restore else "Dragon Poker 要求更新"
        Audit.objects.create(who="worker", event=reason + "，已暫停派機", note=f"DP {version[0]} ({version[1]})")
    return True


def verify_installation(phone, rental, target):
    actual = installed_version(phone)
    if actual == target or (rental.lease.get("verified") and actual[1] > target[1]):
        if actual[1] != rental.lease.get("installed_code", rental.lease.get("version_code")):
            rental.update(installed_code=actual[1])
        return
    if rental.just_restored and actual[1] < target[1] and suspend(rental, actual, stale_restore=True):
        raise UpdateRequired(dispatch.UPDATE_REQUIRED)
    raise Unrecognized("遊戲版本與母機備份不符，沒有啟動遊戲或送出引繼。")


def check_prompt(phone, rental, im=None):
    def observe():
        phone.check_game()
        return cv.resize(phone.image(), (540, 1200), interpolation=cv.INTER_AREA)

    if im is None:
        im = observe()
        if seen(im, "home") or seen(im, "title") or transfer_title(im):
            return
    if not mandatory_update(im):
        return
    if rental.stop.wait(.6) or not mandatory_update(observe()):
        raise Unrecognized("未能再次核對遊戲更新提示，已停止。")
    version = installed_version(phone)
    phone.check_game()
    if suspend(rental, version):
        raise UpdateRequired(dispatch.UPDATE_REQUIRED)
    if rental.lease.get("installed_code") == version[1]:
        raise UpdateRequired("Dragon Poker 要求更新，已保留原機。如有較新版備份，下次提交任務時會安排更新。")
    raise UpdateRequired("Dragon Poker 要求更新，請聯絡管理員核對版本。")
