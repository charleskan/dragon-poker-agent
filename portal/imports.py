"""Server-selected paths, guarded image dimensions, account-specific activity samples."""

from collections import Counter
from contextlib import contextmanager
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import struct

import cv2 as cv
from django.conf import settings
from django.contrib.auth import get_user
from django.contrib.auth.models import User
from django.db import transaction
from django.utils.crypto import salted_hmac

from drapo.device import api_key, Clousd
from drapo.registration import clean, learn, load_screen, recognize, Unrecognized
from drapo.route import known_route
from .accounts import allowed, audit, tenant_for
from .game import observe, read_rows, record, stamp
from .http import Problem, api
from .identity import Identity, NAME
from .models import Membership, Tenant
from .providers import local_devices
from .views import check_version, preferences


def occupied():
    used = set()
    for name, move in Tenant.objects.values_list("device", "handover"):
        if name:
            used.add(name)
        if move.get("previous"):
            used.add(move["previous"]["device"])
        used.update(move.get("retired", []))
    return used


def available():
    if settings.CLOUD:
        from .dispatch import devices as worker_devices
        rows = worker_devices()
    elif settings.TESTING:
        return {}
    else:
        try:
            rows = Clousd(api_key()).devices()
        except Exception:
            raise Problem("未能讀取 Clousd 裝置清單，請檢查連線。", 502) from None
    used = occupied()
    pending = set(Tenant.objects.filter(handover__has_key="cloud_key").values_list("label", flat=True))
    names = Counter(item.get("name") for item in rows)
    labels = Counter(item.get("label") for item in rows)
    result = {}
    for row in rows:
        name, label = row.get("name"), row.get("label")
        # Clousd's inventory may omit "kind" on stored cloud devices. It
        # includes "stored" on these rows, even on the stopped list.
        cloud = row.get("kind") == "cloud" or (row.get("kind") is None and "stored" in row)
        if (
            not name
            or not label
            or name in used
            or label in pending
            or names[name] != 1
            or labels[label] != 1
            or not cloud
            or row.get("state") != "stopped"
        ):
            continue
        token = salted_hmac("drapo.device", name + "\0" + label, algorithm="sha256").hexdigest()
        result[token] = (name, label)
    return result


def inventory(provider):
    if provider == "clousd":
        return available()
    if provider != "adb" or settings.CLOUD:
        raise Problem("找不到這個裝置來源。")
    used = occupied()
    try:
        return {d.token: (d.name, d.label) for d in local_devices() if d.name not in used}
    except (OSError, ValueError):
        raise Problem("請檢查自管裝置清單格式及檔案權限。", 409) from None


@api(admin=True)
def devices(request):
    provider = request.GET.get("provider", "clousd")
    return {
        "devices": [dict(id=k, label=v[1], provider=provider) for k, v in inventory(provider).items()]
    }


@api("POST", admin=True)
@transaction.atomic
def enable_play(request, tid):
    t = tenant_for(request, tid, operate=True)
    check_version(t, request.data.get("revision"))
    if (not t.can_enable_play or set(request.data) != {"revision", "dedicated"}
            or request.data["dedicated"] is not True):
        raise Problem("請先核對這部手機由 Drapo 建立、只供本租戶使用，且已取消其他人的控制權。", 409)
    t.handover["managed_play"] = True
    t.revision += 1
    t.save(update_fields=["handover", "revision"])
    audit(request.user, "為原有專屬預留啟用 Google Play 自動安裝", t)
    return {"revision": t.revision}


@api("POST", admin=True)
def reserve(request, tid):
    data = request.data
    if set(data) - {"revision", "device", "provider", "owner", "release", "replace", "grantOperator"}:
        raise Problem("預留時只接受裝置和操作員資料，請勿提交帳密。")
    release = data.get("release") is True
    replace = data.get("replace") is True
    create = data.get("device") == "new"
    grant = data.get("grantOperator", False)
    if type(grant) is not bool or grant and not create:
        raise Problem("請核對新手機持有人的操作權限。")
    if create and (data.get("provider") != "clousd" or replace or release):
        raise Problem("只有未綁定的新租戶可以選擇自動建立 Clousd 手機。")

    def valid(t):
        if release:
            return not replace and t.can_release
        if replace:
            return bool(t.signature and t.device and not t.reserved)
        return not (t.device or t.signature or t.original or t.reserved)

    t = tenant_for(request, tid, operate=True)
    check_version(t, data.get("revision"))
    if not valid(t):
        raise Problem("已有角色的裝置不能重新分配。", 409)
    if not release:
        if type(data.get("owner")) != int or type(data.get("device")) != str:
            raise Problem("請選擇有操作權限的使用者和專屬裝置。")
        device = (
            (None, "Drapo JP " + secrets.token_hex(8))
            if create
            else inventory(data.get("provider")).get(data["device"])
        )
        if not device:
            raise Problem("沒有此可用的裝置，請重新核對。", 409)
    with transaction.atomic():
        t = tenant_for(request, tid, operate=True)
        check_version(t, data.get("revision"))
        if not valid(t):
            raise Problem("這個租戶的綁定已更新。", 409)
        if release:
            previous = t.handover.pop("previous", {})
            t.device = previous.get("device")
            t.enrollee = None
            t.label = previous.get("label", "")
            t.provider = previous.get("provider", "clousd")
            t.phone_state = previous.get("phone_state", {})
            t.handover.pop("started", None)
            t.handover.pop("cloud_key", None)
            t.handover.pop("managed_play", None)
            t.handover.pop("submitted", None)
        else:
            owner = User.objects.filter(pk=data["owner"], is_active=True).first()
            if grant:
                # Only an explicit administrator choice can add a new membership.
                # Never upgrade a viewer or replace access to unrelated tenants.
                if (
                    not owner
                    or owner.is_superuser
                    or Membership.objects.filter(tenant=t, user=owner).exists()
                ):
                    raise Problem("此成員權限已變更，請在「成員與權限」核對。", 409)
                Membership.objects.create(tenant=t, user=owner, operate=True)
                audit(request.user, "授予引繼持有人租戶操作權限", t, owner.username)
            if not owner or not allowed(owner, t):
                raise Problem("請選擇獲授權操作此租戶的使用者。", 403)
            if device[0] in occupied():
                raise Problem("此裝置已有其他角色或已預留。", 409)
            if replace:
                t.handover["previous"] = dict(
                    device=t.device, label=t.label, provider=t.provider, phone_state=t.phone_state
                )
            t.handover["started"] = False
            if create:
                # The public dashboard label and private idempotency key are unrelated.
                t.handover["cloud_key"] = secrets.token_hex(16)
                t.handover["managed_play"] = True
            t.provider = data["provider"]
            t.device, t.label = device
            t.enrollee = owner
            t.phone_state = {
                "state": "stopped" if t.provider == "clousd" and not create else "unknown",
                "time": stamp(),
            }
        t.revision += 1
        t.save()
        event = (
            "預留全新 Clousd 手機"
            if create
            else "取消預留" if release else "預留換機裝置" if replace else "預留引繼裝置"
        )
        audit(request.user, event, t)
    return {"revision": t.revision}


def dimensions(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") and len(data) >= 24:
        return (*struct.unpack(">II", data[16:24]), ".png")
    if data.startswith(b"\xff\xd8"):
        i = 2
        while i + 9 < len(data) and data[i] == 255:
            i += 1
            if data[i] == 255:
                continue
            n = int.from_bytes(data[i + 1 : i + 3], "big")
            if n < 2 or i + 1 + n > len(data) or data[i] in (0xD9, 0xDA):
                break
            if data[i] in (0xC0, 0xC1, 0xC2) and n >= 8:
                h, w = struct.unpack(">HH", data[i + 4 : i + 8])
                return w, h, ".jpg"
            i += 1 + n
    raise Problem("請上載完整的 PNG 或 JPEG 遊戲截圖。")


@contextmanager
def uploaded(request, t, minimum, maximum):
    files = request.FILES.getlist("files")
    if (
        not minimum <= len(files) <= maximum
        or set(request.FILES) != {"files"}
        or any(f.size > 12_000_000 for f in files)
    ):
        raise Problem("請檢查截圖數量，每張上限為 12 MB。")
    t.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=t.folder) as tmp:
        paths = []
        for i, f in enumerate(files):
            data = f.read()
            w, h, suffix = dimensions(data)
            if not (540 <= w <= 2160 and abs(h / w - 20 / 9) < 0.003):
                raise Problem("需要完整的 20:9 直向遊戲畫面，最少 540 × 1200。")
            path = Path(tmp) / (str(i) + suffix)
            path.write_bytes(data)
            paths.append(path)
        try:
            yield paths
        except Unrecognized as error:
            raise Problem(str(error)) from None
        except (cv.error, ValueError):
            raise Problem("無法核對角色、選單或活動內容，沒有寫入。") from None


def writable(request, tid, admin=False):
    # Permissions can change while a file is being decoded or OCR runs.
    request.user = get_user(request)
    if not request.user.is_authenticated or (admin and not request.user.is_superuser):
        raise Problem("權限已更新，請重新登入。", 403)
    t = tenant_for(request, tid, operate=True)
    try:
        rev = int(request.POST.get("revision", ""))
    except ValueError:
        raise Problem("請重新載入角色資料。", 409) from None
    check_version(t, rev)
    return t


def matches_name(im, name):
    x, y, w, h = NAME
    found = [
        r["text"]
        for r in recognize(im)
        if x <= r["x"] < x + w and y - 2 <= r["y"] < y + h and r["confidence"] >= 0.5
    ]
    names = {clean("".join(found)), clean(read_rows([im[y : y + h, x : x + w]])[0])}
    return clean(name) in names


@api("POST", admin=True, file=True)
def enrol(request, tid):
    if settings.CLOUD:
        raise Problem("請在租戶管理預留手機，再由持有人確認遊戲首頁。")
    t = writable(request, tid, admin=True)
    if t.signature or t.device or t.reserved:
        raise Problem("這個租戶已綁定手機。", 409)
    device = available().get(request.POST.get("device"))
    if not device:
        raise Problem("未能確認一部未綁定且已關機的雲手機。", 409)
    with uploaded(request, t, 1, 1) as paths:
        im = load_screen(paths[0])
        identity = Identity.from_home(im)
        if not matches_name(im, t.character):
            raise Problem("截圖上的角色名稱與登記資料不符或未看清楚。")
        readings = observe([im], identity)
    with transaction.atomic():
        t = writable(request, tid, admin=True)
        for encoded in Tenant.objects.exclude(signature=None).values_list("signature", flat=True):
            if Identity(encoded).owns(im):
                raise Problem("已登記相同的角色畫面，不能重複綁定。", 409)
        t.device, t.label = device
        t.signature = identity.raw
        t.profile = record({}, readings, "import")
        t.phone_state = {"state": "stopped", "time": stamp()}
        t.revision += 1
        t.preferences = preferences(t)
        t.save()
        audit(request.user, "綁定雲手機", t)
    return {"revision": t.revision}


@api("POST", file=True)
def upload(request, tid):
    if settings.CLOUD:
        raise Problem("請使用雲手機同步或掃描活動，雲端不接收私人截圖。")
    t = writable(request, tid)
    if not t.signature or t.reserved:
        raise Problem("請先請管理員綁定角色。", 409)
    identity = Identity(t.signature)
    kind = request.POST.get("type")
    if kind not in ("profile", "activity"):
        raise Problem("請指定畫面類別。")
    event = kind == "activity"
    selected = None
    with uploaded(request, t, 4 if event else 1, 4 if event else 6) as paths:
        if event:
            q = learn(
                paths,
                known_route("private/pve", "local"),
                folder=paths[0].parent / "labels",
                identity=identity,
                role_box=NAME,
            )
            selected = q.key
        else:
            readings = observe([load_screen(p) for p in paths], identity)
        with transaction.atomic():
            t = writable(request, tid)
            if event:
                folder = t.folder / "activities"
                folder.mkdir(mode=0o700, exist_ok=True)
                if not (folder / selected).exists():
                    q.folder.rename(folder / selected)
                audit(request.user, "匯入活動", t, q.title)
            else:
                t.profile = record(t.profile, readings, "import")
                t.preferences = preferences(t)
                audit(request.user, "匯入角色截圖", t)
            t.revision += 1
            t.save(update_fields=["profile", "preferences", "revision"])
    return {"revision": t.revision, "selected": selected}
