"""One dedicated Play profile. Only the handset worker can read it in Cloud Run."""

from base64 import b64decode, b64encode

import ctypes
from dataclasses import dataclass
from functools import lru_cache
import json
import os
import re
import subprocess
import sys
from threading import Lock

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

from scripts.google_play import BASE, CACHE, HELPER, window_open
from .accounts import audit, throttle
from .models import Audit
from .http import Problem, api

SECRET_URL = "https://secretmanager.googleapis.com/v1/projects/drapo-prod-12345/secrets/drapo-google-play"
SAVED = "更新專用 Google Play 帳號"
_lock = Lock()
_window = None


class ProfileUnavailable(RuntimeError):
    pass


@dataclass(frozen=True, repr=False)
class Login:
    email: str
    password: str
    standard_terms: bool = False


def _supported():
    # Tests may change Django settings to exercise a simulated provider.
    return (not settings.CLOUD and sys.platform == "darwin" and not settings.TESTING
            and os.getenv("DRAPO_TESTING") != "1")


@lru_cache(maxsize=1)
def _library():
    for entry in (CACHE, HELPER):
        if entry.is_symlink() or entry.stat().st_uid != os.getuid() or entry.stat().st_mode & 0o022:
            raise ProfileUnavailable()
    lib = ctypes.CDLL(str(HELPER))
    lib.drapo_play_status.argtypes = []
    lib.drapo_play_status.restype = ctypes.c_int32
    lib.drapo_play_read.argtypes = [ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int32]
    lib.drapo_play_read.restype = ctypes.c_int32
    return lib


def state():
    if not _supported():
        return "unavailable"
    if not HELPER.exists():
        return "missing"
    try:
        return {0: "missing", 1: "ready"}.get(_library().drapo_play_status(), "locked")
    except (AttributeError, OSError, ProfileUnavailable):
        return "unavailable"


@sensitive_variables()
def _headers(method, url):
    import google.auth
    from google.auth.transport.requests import Request

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    headers = {}
    credentials.before_request(Request(), method, url, headers)
    return headers


@sensitive_variables()
def _worker_record():
    # No secret in the image, web runtime configuration, Terraform or Actions.
    if settings.COMPONENT != "worker":
        raise ProfileUnavailable()
    import requests

    url = SECRET_URL + "/versions/latest:access"
    response = requests.get(url, headers=_headers("GET", url), timeout=(5, 10), allow_redirects=False)
    if response.status_code != 200:
        raise ProfileUnavailable()
    return json.loads(b64decode(response.json()["payload"]["data"], validate=True))


@sensitive_variables()
def _local_record():
    if not _supported():
        raise ProfileUnavailable()
    buf = (ctypes.c_ubyte * 8192)()
    try:
        n = _library().drapo_play_read(buf, len(buf))
        if not 0 < n < len(buf):
            raise ProfileUnavailable()
        return json.loads(ctypes.string_at(buf, n))
    finally:
        ctypes.memset(buf, 0, len(buf))


@sensitive_variables()
def _parse(record):
    try:
        email, secret = record["email"], record["password"]
        terms = record["standardTerms"]
        if (
            not isinstance(email, str)
            or not email.isprintable()
            or len(email) > 254
            or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)
            or not isinstance(secret, str)
            or not 0 < len(secret) <= 1024
            or not secret.isprintable()
            or type(terms) is not bool
        ):
            raise ProfileUnavailable()
        return Login(email, secret, terms)
    except (TypeError, KeyError):
        raise ProfileUnavailable() from None


@sensitive_variables()
def load():
    try:
        return _parse(_worker_record() if settings.CLOUD else _local_record())
    except Exception:
        # Transport and decoder exceptions may contain data from the provider.
        raise ProfileUnavailable() from None


def _local(request):
    return settings.LOCAL and request.META.get("REMOTE_ADDR") in ("127.0.0.1", "::1")


def _active_window():
    global _window
    if _window is not None and _window.poll() is None:
        return True
    _window = None
    return _supported() and window_open()


def details(request):
    if settings.CLOUD:
        # Deliberately report only our last acknowledged write. No IAM permission
        # to inspect, list or read back secret versions is needed by web.
        last = Audit.objects.filter(event=SAVED).order_by("-at").values_list("at", flat=True).first()
        return dict(status="saved" if last else "unknown", savedAt=last,
                    canConfigure=settings.COMPONENT == "web" and request.is_secure(), window=False)
    with _lock:
        active = _active_window()
    return dict(status=state(), canConfigure=_local(request) and _supported(), window=active)


@api(admin=True)
def info(request):
    return details(request)


@api("POST", admin=True)
@sensitive_variables()
def save_cloud(request):
    if not settings.CLOUD or settings.COMPONENT != "web" or not request.is_secure():
        raise Problem("只可在雲端 Drapo 的 HTTPS 網頁設定。", 403)
    data = request.data
    if (set(data) != {"email", "password", "standardTerms", "dedicated"}
            or data["dedicated"] is not True):
        raise Problem("請核對遊戲專用 Google 帳號。")
    try:
        login = _parse(data)
    except ProfileUnavailable:
        raise Problem("請核對 Google Play 電郵及密碼格式。") from None
    throttle(request, "play-profile-" + str(request.user.pk))
    import requests

    url = SECRET_URL + ":addVersion"
    try:
        value = json.dumps(dict(email=login.email, password=login.password,
                                standardTerms=login.standard_terms)).encode("utf-8")
        # Exactly one POST. A timeout may have created a new version already.
        response = requests.post(url, headers=_headers("POST", url),
                                 json={"payload": {"data": b64encode(value).decode("ascii")}},
                                 timeout=(5, 15), allow_redirects=False)
        if response.status_code in (403, 404):
            raise ProfileUnavailable()
        if response.status_code != 200 or response.json().get("state") != "ENABLED":
            raise ValueError
    except ProfileUnavailable:
        raise Problem("未能寫入 drapo-google-play，請核對 Secret Manager 密鑰及 Web 新增版本權限。", 503) from None
    except Exception:
        raise Problem("未能確認儲存結果，沒有重送。請先在 Secret Manager 核對版本。", 502) from None
    audit(request.user, SAVED)
    return {"saved": True}


@api("POST", admin=True)
def configure(request):
    global _window
    if not _local(request) or not _supported():
        raise Problem("請在執行 Drapo 的 Mac 設定 Google Play。", 403)
    if request.data != {"open": True} or request.data.get("open") is not True:
        raise Problem("登入資料只可以在 Mac 的設定視窗輸入。")
    with _lock:
        if _active_window():
            raise Problem("Google Play 設定視窗已在 Mac 上開啟。", 409)
        try:
            _window = subprocess.Popen(
                [sys.executable, "-m", "scripts.google_play"],
                cwd=BASE,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except OSError:
            raise Problem("請在 Mac 打開 GooglePlay.command。", 503) from None
    audit(request.user, "開啟本機 Google Play 設定")
    return {"opened": True}
