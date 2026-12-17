"""Stateless Streamable HTTP for multiple Cloud Run instances.

The private FastAPI application has no network listener. fastapi-mcp can only
reach the three projections below, even if a new console action is added.
"""
from uuid import UUID

import httpx

from django.conf import settings
from django.db import close_old_connections
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from fastapi_mcp import FastApiMCP
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings

from scripts.dashboard import catalogue
from .accounts import visible
from .audience import PHASES
from .game import value
from .jobs import catalogue_for
from .mcp_access import authenticate


READ_TOOLS = ("list_characters", "list_stages", "get_progress")


def _admin(request):
    user = authenticate(request.headers.get("authorization"))
    if not user:
        raise HTTPException(401, "MCP authorization expired")
    return user


def _game(request, game_id):
    tenant = visible(_admin(request)).filter(pk=game_id, enabled=True).first()
    if not tenant:
        raise HTTPException(404, "Unknown game")
    return tenant


def tools():
    service = FastAPI(title="Drapo", docs_url=None, redoc_url=None, openapi_url=None)

    @service.get("/characters", operation_id="list_characters")
    def characters(request: Request):
        """List enabled game characters with their game_id, level and available stamina."""
        close_old_connections()
        try:
            return [{"game_id": str(t.pk), "character": t.display_character,
                     "level": value(t.profile, "level"), "stamina": value(t.profile, "stp"),
                     "capacity": value(t.profile, "capacity")}
                    for t in visible(_admin(request)).filter(enabled=True).only("id", "character", "alias", "profile")]
        finally:
            close_old_connections()

    @service.get("/characters/{game_id}/stages", operation_id="list_stages")
    def stages(request: Request, game_id: UUID):
        """List available stages and stamina costs for a game_id from list_characters."""
        close_old_connections()
        try:
            return [q for q in catalogue(catalogue_for(_game(request, game_id)))
                    if not q["expired"] and not q["unlock"]]
        finally:
            close_old_connections()

    @service.get("/characters/{game_id}/progress", operation_id="get_progress")
    def progress(request: Request, game_id: UUID):
        """Read the last job, stage and completed round count. No input or gameplay actions."""
        close_old_connections()
        try:
            t = _game(request, game_id)
            job = t.jobs.only("detail", "action", "active", "result", "updated").first()
            if not job:
                return {"active": False}
            phase = job.detail.get("phase", "check")
            return {"active": job.active, "action": job.action, "result": job.result,
                    "phase": PHASES.get(phase, phase), "updated": job.updated,
                    **{key: job.detail.get(key) for key in ("id", "count", "done")}}
        finally:
            close_old_connections()

    return service


def build():
    # The stock mount stores sessions in a process. Use the SDK's stateless
    # transport so every replica can authorize a request and no replica holds
    # the client's token or an open MCP session between requests.
    service = tools()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=service, raise_app_exceptions=False),
                               trust_env=False, base_url="http://drapo.internal", timeout=10)
    adapter = FastApiMCP(service, http_client=client, name="Drapo", include_operations=list(READ_TOOLS),
                         headers=["authorization"])
    if {t.name for t in adapter.tools} != set(READ_TOOLS):
        raise RuntimeError("Unexpected MCP tool list")
    return adapter, client


class MCPResponse(Response):
    def __init__(self, server):
        super().__init__()
        self.server = server

    async def __call__(self, scope, receive, send):
        settings_for_transport = TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=[settings.ORIGIN_HOST],
            allowed_origins=[settings.ORIGIN],
        )
        manager = StreamableHTTPSessionManager(
            app=self.server, stateless=True, json_response=True,
            security_settings=settings_for_transport, max_request_body_size=96_000,
        )
        async with manager.run():
            await manager.handle_request(scope, receive, send)
