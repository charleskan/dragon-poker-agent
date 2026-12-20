"""Small same-origin JSON layer. Return application messages, never service errors."""

import json
from functools import wraps
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import DisallowedHost, RequestDataTooBig, TooManyFilesSent, ValidationError
from django.http import HttpResponse, JsonResponse
from django.db import IntegrityError


class Problem(Exception):
    def __init__(self, message, status=400):
        self.status = status
        self.message = message
        super().__init__(message)


class JPEG(bytes):
    """Explicit binary result for a private screenshot, never a generic file endpoint."""


def reply(data, status=200):
    if isinstance(data, JPEG) and not data:
        return HttpResponse(status=204)
    if isinstance(data, JPEG):
        return HttpResponse(data, status=status, content_type="image/jpeg")
    return JsonResponse(data, status=status, json_dumps_params={"ensure_ascii": False})


def error(message, status=400):
    return reply({"error": message}, status)


def bad_csrf(request, reason=""):
    return error("登入狀態已更新，請重新載入網頁。", 403)


def parse(request):
    if request.content_type != "application/json":
        raise Problem("請用 JSON 提交設定。", 415)
    if len(request.body) > 96_000:
        raise Problem("資料過大。", 413)
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise Problem("無效的資料格式。") from None
    if type(data) is not dict:
        raise Problem("無效的資料格式。")
    return data


@dataclass(frozen=True)
class Operation:
    """The callable is a domain operation, including any transaction decorator."""
    call: object
    method: str
    public: bool
    admin: bool
    file: bool

    def authorize(self, request):
        if not self.public and not request.user.is_authenticated:
            raise Problem("請先登入。", 401)
        if self.admin and not request.user.is_superuser:
            raise Problem("只有管理員可以進行這項操作。", 403)


def api(method="GET", *, public=False, admin=False, file=False):
    def decorate(view):
        operation = Operation(view, method, public, admin, file)

        # Compatibility for the Django test client and the isolated local trial.
        @wraps(view)
        def checked(request, *args, **kwargs):
            if request.method != method:
                return error("不支援的請求。", 405)
            try:
                operation.authorize(request)
                if method == "POST" and not file:
                    request.data = parse(request)
                return reply(view(request, *args, **kwargs))
            except Problem as e:
                from .audience import player_error
                return error(player_error(request, e.message), e.status)
            except (RequestDataTooBig, TooManyFilesSent):
                return error("檔案過多或過大。", 413)
            except ValidationError:
                return error("請檢查輸入的資料。")
            except IntegrityError:
                return error("資料已存在或剛被更新，請重新核對。", 409)

        checked.operation = operation
        return checked

    return decorate


class LocalHeaders:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            host = request.get_host().lower()
        except DisallowedHost:
            return error("網址不符。", 400)
        if host != settings.ORIGIN_HOST.lower() and not (settings.TESTING and host == "testserver"):
            return error("網址不符。", 400)
        if request.headers.get("Sec-Fetch-Site") == "cross-site" and (
            request.method != "GET" or request.path.startswith("/api/")
        ):
            return error("不接受跨站請求。", 403)
        response = self.get_response(request)
        response["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; font-src 'self'; base-uri 'none'; object-src 'none'; "
            "form-action 'self'; frame-ancestors 'none'"
        )
        response["Cache-Control"] = "private, no-store"
        response["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response["Cross-Origin-Resource-Policy"] = "same-origin"
        return response
