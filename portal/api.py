"""Drapo's FastAPI application. Start via portal.cloud or portal.launch."""
from contextlib import asynccontextmanager
from io import BytesIO
from tempfile import SpooledTemporaryFile
from typing import Any
from uuid import UUID

import anyio
from django.conf import settings
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from . import assets, mcp_access, realtime, views
from .asgi_security import SameOrigin, database, execute, json_response, principal, session_request
from .http import Problem
from .routes import OPERATIONS

JSON_LIMIT = 96_000
UPLOAD_LIMIT = 72_050_000


@asynccontextmanager
async def lifespan(app):
    # Limit synchronous DB workers independently of concurrent open streams.
    limiter = anyio.to_thread.current_default_thread_limiter()
    old_limit = limiter.total_tokens
    limiter.total_tokens = 8
    try:
        yield
    finally:
        limiter.total_tokens = old_limit
        await realtime.shutdown()
        for _, client in app.state.bridges.values():
            await client.aclose()
        app.state.bridges.clear()


def _handler(operation, by_game):
    """Bind typed FastAPI parameters without registering any WSGI handler."""
    if operation.file:
        async def upload(request: Request, tid: UUID):
            if settings.CLOUD:
                # The cloud never saves screenshots from a browser.
                return await run_in_threadpool(execute, request.scope, operation, None, {"tid": tid})
            with SpooledTemporaryFile(max_size=1_000_000, dir=settings.STATE) as body:
                async for chunk in request.stream():
                    if body.tell() + len(chunk) > UPLOAD_LIMIT:
                        raise Problem("上傳資料過大。", 413)
                    await run_in_threadpool(body.write, chunk)
                size = body.tell()
                await run_in_threadpool(body.seek, 0)
                scope = request.scope.copy()
                scope["headers"] = [(k, v) for k, v in scope["headers"] if k != b"content-length"]
                scope["headers"].append((b"content-length", str(size).encode()))
                return await run_in_threadpool(execute, scope, operation, None, {"tid": tid}, body)
        return upload

    if operation.method == "POST":
        if by_game:
            def submit_game(request: Request, tid: UUID, body: dict[str, Any]):
                return execute(request.scope, operation, body, {"tid": tid})
            return submit_game

        def submit(request: Request, body: dict[str, Any]):
            return execute(request.scope, operation, body, {})
        return submit

    if by_game:
        def get_game(request: Request, tid: UUID):
            return execute(request.scope, operation, None, {"tid": tid})
        return get_game

    def get(request: Request):
        return execute(request.scope, operation, None, {})
    return get


class LiveStream(StreamingResponse):
    async def stream_response(self, send):
        try:
            await super().stream_response(send)
        finally:
            # Starlette can cancel the task while a chunk is being sent.
            with anyio.CancelScope(shield=True):
                await self.body_iterator.aclose()


def _read(scope, identity, game, check_worker):
    with database():
        request, _ = session_request(scope, BytesIO())
        try:
            user = request.user
            if (not user.is_authenticated or
                    (user.pk, user.is_superuser, request.session.session_key) != identity):
                return None
            if check_worker:
                views._check_worker()
            return views.snapshot(user, game)
        finally:
            request.close()


async def events(request: Request, game: UUID | None = None):
    identity = await run_in_threadpool(principal, request.scope)
    uid, admin, key = identity

    # A crashed worker will never send a final NOTIFY. Bound recovery even if
    # another tenant keeps waking this connection with unrelated progress.
    next_check = anyio.current_time() + realtime.RECHECK
    busy = False

    async def snapshot():
        nonlocal next_check, busy
        check = busy and anyio.current_time() >= next_check
        if check:
            next_check = anyio.current_time() + realtime.RECHECK
        result = await run_in_threadpool(_read, request.scope, identity, game, check)
        busy = bool(result and any(card["busy"] for card in result[0]["games"]))
        return result

    stream = realtime.events(snapshot, user_id=uid, session_key=key, is_admin=admin)
    return LiveStream(stream, media_type="text/event-stream", headers={
        "Cache-Control": "private, no-store, no-transform", "X-Accel-Buffering": "no",
    })


def _valid_bearer(value, test):
    with database():
        authenticate = mcp_access.authenticate_test if test else mcp_access.authenticate
        return authenticate(value) is not None


async def mcp(request: Request):
    test = request.scope["route"].path == "/mcp/test"
    if (len(request.headers.getlist("authorization")) != 1 or
            not await run_in_threadpool(_valid_bearer, request.headers.get("authorization"), test)):
        response = json_response({"error": "需要有效的 MCP 連線權杖。"}, 401)
        response.headers["WWW-Authenticate"] = 'Bearer realm="Drapo"'
        return response
    # Keep the SDK and its OpenAPI conversion off the console's cold start.
    state = request.app.state
    if test not in state.bridges:
        async with state.bridge_lock:
            if test not in state.bridges:
                def build():
                    from . import mcp_server
                    return mcp_server.build(test=test)
                state.bridges[test] = await run_in_threadpool(build)
    from .mcp_server import MCPResponse
    return MCPResponse(state.bridges[test][0].server)


def create_app():
    app = FastAPI(title="Drapo", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
                  redirect_slashes=False, max_body_size=128_000 if settings.CLOUD else UPLOAD_LIMIT)
    app.state.bridges = {}
    app.state.bridge_lock = anyio.Lock()
    app.add_middleware(SameOrigin)
    app.add_api_route("/", assets.index, methods=["GET", "HEAD"], include_in_schema=False)
    app.add_api_route("/assets/{name}", assets.serve, methods=["GET", "HEAD"], include_in_schema=False)
    app.add_api_route("/api/events", events, methods=["GET"], response_class=LiveStream)
    app.add_api_route("/mcp/test", mcp, methods=["POST"], max_body_size=JSON_LIMIT, include_in_schema=False)
    app.add_api_route("/mcp", mcp, methods=["POST"], max_body_size=JSON_LIMIT, include_in_schema=False)
    for path, handler in OPERATIONS:
        operation = handler.operation
        limit = UPLOAD_LIMIT if operation.file and not settings.CLOUD else JSON_LIMIT
        name = operation.call.__name__
        app.add_api_route(path, _handler(operation, "{tid}" in path), methods=[operation.method],
                          name=name, operation_id=name, max_body_size=limit)

    @app.exception_handler(Problem)
    async def problem(request, exc):
        return json_response({"error": exc.message}, exc.status)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        # Default validation messages include rejected input, possibly a password.
        if request.method == "POST" and request.headers.get("content-type", "").split(";")[0] != "application/json":
            return json_response({"error": "請用 JSON 提交設定。"}, 415)
        return json_response({"error": "請檢查輸入的資料。"}, 400)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        reason = {404: "找不到網頁。", 405: "不支援的請求。", 413: "資料過大。"}
        return json_response({"error": reason.get(exc.status_code, "無效的請求。")}, exc.status_code)

    return app


def serve(host, port):
    import uvicorn

    app = create_app()
    uvicorn.run(app, host=host, port=port, access_log=False, server_header=False,
                proxy_headers=False, log_level="warning", timeout_graceful_shutdown=8,
                ws="none")
