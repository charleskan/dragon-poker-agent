"""One Mac-only Google Play profile. No HTTP field accepts or returns credentials."""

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
from .accounts import audit
from .http import Problem, api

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
    return sys.platform == "darwin" and not settings.TESTING and os.getenv("DRAPO_TESTING") != "1"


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
def load():
    if not _supported():
        raise ProfileUnavailable()
    buf = (ctypes.c_ubyte * 8192)()
    try:
        n = _library().drapo_play_read(buf, len(buf))
        if not 0 < n < len(buf):
            raise ProfileUnavailable()
        record = json.loads(ctypes.string_at(buf, n))
        email, secret = record["email"], record["password"]
        terms = record["standardTerms"]
        if (
            not isinstance(email, str)
            or len(email) > 254
            or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)
            or not isinstance(secret, str)
            or not 0 < len(secret) <= 1024
            or re.search(r"[\x00-\x1f\x7f]", secret)
            or type(terms) is not bool
        ):
            raise ProfileUnavailable()
        return Login(email, secret, terms)
    except (AttributeError, OSError, TypeError, ValueError, KeyError, ProfileUnavailable):
        raise ProfileUnavailable() from None
    finally:
        ctypes.memset(buf, 0, len(buf))


def _local(request):
    return settings.LOCAL and request.META.get("REMOTE_ADDR") in ("127.0.0.1", "::1")


def _active_window():
    global _window
    if _window is not None and _window.poll() is None:
        return True
    _window = None
    return _supported() and window_open()


def details(request):
    with _lock:
        active = _active_window()
    return dict(status=state(), canConfigure=_local(request) and _supported(), window=active)


@api(admin=True)
def info(request):
    return details(request)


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
