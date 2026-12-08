"""MCP over streamable HTTP for the remote host, on 127.0.0.1 only."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Optional

import mcp.types as types
import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from frontdesk import Desk, DeskError, tools
from frontdesk.hosts.remote.access import Verifier, cloudflare_access
from frontdesk.hosts.remote.host import RemoteHost
from frontdesk.offers import attach, load_catalog

logger = logging.getLogger("frontdesk.remote")

INSTRUCTIONS = tools.INSTRUCTIONS + """
You are reached through a remote connector and cannot be woken. Nothing outside can start a turn
for you: whatever is for you waits. Messages appear at the end of any tool result, after the
result itself, and count as taken in on your next call. Call `listings` to check. To wait for an
answer, end your turn.
"""


def build_server(host: RemoteHost) -> Server:
    server: Server = Server("frontdesk", instructions=INSTRUCTIONS)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [types.Tool(name=t["name"], description=t["description"], inputSchema=t["input"]) for t in tools.TOOLS]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
        return [types.TextContent(type="text", text=text) for text in await host.call(name, arguments)]

    return server


def build_app(host: RemoteHost, verify: Verifier) -> Starlette:
    manager = StreamableHTTPSessionManager(build_server(host), stateless=True)

    async def mcp_endpoint(scope, receive, send):
        token = dict(scope["headers"]).get(b"cf-access-jwt-assertion", b"").decode()
        if not token or not verify(token):
            await PlainTextResponse("refused", status_code=403)(scope, receive, send)
            return
        await manager.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    from starlette.routing import Mount
    return Starlette(routes=[Mount("/mcp", app=mcp_endpoint)], lifespan=lifespan)


def set_presence(desk: Desk) -> None:
    """The identity syncs as unavailable: attending is not the same as someone being there.

    A message it sends still flips the homeserver to online for about ten seconds, so ``find`` can show it
    as there for that long after a write."""
    desk.presence = "unavailable"


async def _attend(desk: Desk) -> None:
    """Pump with nobody calling, so held messages, expiry and outcomes still happen."""
    while True:
        try:
            await desk.pump(timeout_ms=5000)
        except Exception as exc:
            logger.warning("front desk: %s", exc)
            await asyncio.sleep(2)


async def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    home = Path(os.environ.get("FRONTDESK_HOME") or Path.home() / ".frontdesk" / "remote").expanduser()
    conversation = os.environ.get("FRONTDESK_REMOTE_CONVERSATION", "duet")
    team, audience = os.environ.get("CF_ACCESS_TEAM_DOMAIN"), os.environ.get("CF_ACCESS_AUD")
    if not team or not audience:
        raise SystemExit("CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD are required: this host has no authless mode.")
    desk = Desk(home, seat=conversation)
    set_presence(desk)
    catalog = load_catalog(home)
    host = RemoteHost(desk, conversation, catalog)
    desk.host = host
    await attach(desk, catalog)
    await host.start_up()
    app = build_app(host, cloudflare_access(team, audience))
    port = int(os.environ.get("FRONTDESK_REMOTE_PORT", "8765"))
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    attend = asyncio.create_task(_attend(desk))
    try:
        await uvicorn.Server(config).serve()
    finally:
        attend.cancel()
        await desk.close()
