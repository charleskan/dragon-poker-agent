"""ASGI security policy and the session boundary for synchronous domain operations."""
from contextlib import contextmanager
from io import BytesIO
import json
import logging

from django.conf import settings
from django.contrib.auth import get_user
from django.contrib.sessions.middleware import SessionMiddleware
from django.contrib.sessions.exceptions import SessionInterrupted
from django.core.exceptions import RequestDataTooBig, TooManyFilesSent, ValidationError, SuspiciousOperation
from django.core.handlers.asgi import ASGIRequest
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, close_old_connections
from django.http import HttpResponse
from django.middleware.csrf import CsrfViewMiddleware
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, Response

from .audience import player_error
from .http import JPEG, Problem


log = logging.getLogger(__name__)


class SameOrigin:
    """A pure ASGI middleware. Never buffers an SSE response."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        host = headers.get("host", "").lower()
        path = scope["path"]
        reject = None
        if (len(headers.getlist("host")) != 1 or
                host != settings.ORIGIN_HOST.lower() and not (settings.TESTING and host == "testserver")):
            reject = JSONResponse({"error": "網址不符。"}, 400)
        elif not settings.LOCAL and scope.get("scheme") != "https" and headers.get("x-forwarded-proto") != "https":
            reject = JSONResponse({"error": "請使用安全連線。"}, 403)
        elif headers.get("sec-fetch-site") == "cross-site" and (
                scope["method"] not in ("GET", "HEAD") or path.startswith(("/api/", "/mcp"))):
            reject = JSONResponse({"error": "不接受跨站請求。"}, 403)
        elif path in ("/api/events", "/mcp", "/mcp/test") and (
                len(headers.getlist("origin")) > 1 or headers.get("origin") not in (None, settings.ORIGIN)):
            reject = JSONResponse({"error": "網址不符。"}, 403)

        started = False

        async def secure(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                h = MutableHeaders(scope=message)
                h["Content-Security-Policy"] = (
                    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                    "connect-src 'self'; font-src 'self'; base-uri 'none'; object-src 'none'; "
                    "form-action 'self'; frame-ancestors 'none'"
                )
                h["X-Frame-Options"] = "DENY"
                h["X-Content-Type-Options"] = "nosniff"
                h["Cross-Origin-Opener-Policy"] = "same-origin"
                h["Cross-Origin-Resource-Policy"] = "same-origin"
                h["Referrer-Policy"] = "no-referrer"
                h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
                h.setdefault("Cache-Control", "private, no-store")
                if not settings.LOCAL:
                    h["Strict-Transport-Security"] = "max-age=86400"
            await send(message)

        try:
            await (reject if reject is not None else self.app)(scope, receive, secure)
        except Exception as exc:
            # SQL errors and transport exceptions may include private values.
            # Never echo the URL, body, credentials or raw exception to logs.
            if settings.TESTING:
                raise
            log.error("Request failed (%s)", type(exc).__name__)
            if started:
                raise RuntimeError("Response interrupted") from None
            await json_response({"error": "目前無法完成操作，請稍後再試。"}, 500)(scope, receive, secure)


@contextmanager
def database():
    """Keep ORM transactions on one worker thread and recycle stale Neon connections."""
    close_old_connections()
    try:
        yield
    finally:
        close_old_connections()


def json_response(data, status=200):
    # Some existing records contain UUIDs or native database timestamps.
    raw = json.dumps(data, cls=DjangoJSONEncoder, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return Response(raw, status_code=status, media_type="application/json")


def session_request(scope, body):
    # Django's session and CSRF primitives keep existing accounts, cookies and login
    # rotation intact across the ASGI switchover. No WSGI or Django router runs here.
    request = ASGIRequest(scope, body)
    session = SessionMiddleware(lambda req: None)
    session.process_request(request)
    request.user = get_user(request)
    return request, session


def execute(scope, operation, fields, params, upload=None):
    """Run the authorization check and transaction in the same thread."""
    with database():
        request, session = session_request(scope, upload if upload is not None else BytesIO())
        csrf = CsrfViewMiddleware(lambda req: None)
        try:
            try:
                csrf.process_request(request)
                if csrf.process_view(request, operation.call, (), params) is not None:
                    raise Problem("登入狀態已更新，請重新載入網頁。", 403)
                operation.authorize(request)
                request.data = fields
                data = operation.call(request, **params)
                if isinstance(data, JPEG):
                    response = Response(data, media_type="image/jpeg") if data else Response(status_code=204)
                else:
                    response = json_response(data)
            except Problem as exc:
                response = json_response({"error": player_error(request, exc.message)}, exc.status)
            except (RequestDataTooBig, TooManyFilesSent):
                return json_response({"error": "檔案過多或過大。"}, 413)
            except (ValidationError, SuspiciousOperation):
                return json_response({"error": "請檢查輸入的資料。"}, 400)
            except IntegrityError:
                return json_response({"error": "資料已存在或剛被更新，請重新核對。"}, 409)
            cookies = HttpResponse(status=response.status_code)
            csrf.process_response(request, cookies)
            try:
                session.process_response(request, cookies)
            except SessionInterrupted:
                return json_response({"error": "請重新登入。"}, 401)
            for cookie in cookies.cookies.values():
                response.headers.append("set-cookie", cookie.OutputString())
            if "Vary" in cookies:
                response.headers["Vary"] = cookies["Vary"]
            return response
        finally:
            request.close()


def principal(scope):
    with database():
        request, _ = session_request(scope, BytesIO())
        try:
            if not request.user.is_authenticated or not request.session.session_key:
                raise Problem("請先登入。", 401)
            return request.user.pk, request.user.is_superuser, request.session.session_key
        finally:
            request.close()
