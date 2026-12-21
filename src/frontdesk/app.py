"""The Front Desk server: the MCP tools at /mcp, sign-in at /signin, a person's approvals at /, one Postgres database."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import asyncpg
import uvicorn
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse

from frontdesk import google_chat, hold, store, telemetry, tools
from frontdesk.deliver import Arrivals
from frontdesk.events import Events
from frontdesk.google_chat import App, Google, GoogleChat
from frontdesk.signin import SCOPE, Approvals, GitHubApp, Pages, ThisMachine, WayIn

LOGO = Path(__file__).parent / "logo"


@dataclass(frozen=True)
class Config:
    database_url: str
    base_url: str
    way_in: WayIn
    secret_key: str
    port: int = 8000
    traces_endpoint: str | None = None
    version: str | None = None
    chat_apps: Mapping[str, App] = field(default_factory=dict)   # an agent's own Google Chat app, by its name
    chat_people: Mapping[str, str] = field(default_factory=dict)   # a person's name here, by their Google account

    @classmethod
    def from_env(cls) -> Config:
        base_url = os.environ["BASE_URL"].rstrip("/")
        return cls(database_url=os.environ["DATABASE_URL"], base_url=base_url, way_in=_way_in(base_url),
                   secret_key=os.environ["SECRET_KEY"], port=int(os.environ.get("PORT", "8000")),
                   traces_endpoint=os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"),
                   version=os.environ.get("OTEL_SERVICE_VERSION"),
                   chat_apps={agent: App(**app) for agent, app in json.loads(os.environ.get("GOOGLE_CHAT_APPS", "{}")).items()},
                   chat_people=json.loads(os.environ.get("GOOGLE_CHAT_PEOPLE", "{}")))


def _way_in(base_url: str) -> WayIn:
    person, client_id = os.environ.get("PERSON"), os.environ.get("GITHUB_CLIENT_ID")
    if bool(person) == bool(client_id):
        raise SystemExit("set either PERSON, for a desk only this machine can reach, or GITHUB_CLIENT_ID")
    if person:
        return ThisMachine(person, base_url)
    return GitHubApp(client_id, os.environ["GITHUB_CLIENT_SECRET"],
                     frozenset(int(id) for id in os.environ["GITHUB_ALLOWED_IDS"].split(",")))


def create_app(pool: asyncpg.Pool, base_url: str, way_in: WayIn, secret_key: str,
               google: Google | None = None, chat_people: Mapping[str, str] | None = None) -> Starlette:
    resource = f"{base_url}/mcp"
    approvals = Approvals(pool, base_url, resource)
    auth = AuthSettings(issuer_url=base_url, resource_server_url=resource, validate_token_resource=True,
                        client_registration_options=ClientRegistrationOptions(
                            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
                        revocation_options=RevocationOptions(enabled=True), required_scopes=[SCOPE])
    arrivals = Arrivals(pool)
    chat = GoogleChat(pool, arrivals, google or Google({}), chat_people or {}, base_url)

    @asynccontextmanager
    async def running(_server: MCPServer) -> AsyncIterator[None]:
        async with arrivals.running(), hold.running(pool, arrivals), chat.running():
            yield

    server = MCPServer("frontdesk", instructions=tools.INSTRUCTIONS, auth_server_provider=approvals, auth=auth,
                       extensions=[Events(pool, arrivals, approvals)], middleware=[telemetry.Refusals()],
                       lifespan=running)
    tools.register(server, pool, approvals)
    pages = Pages(approvals, way_in, secret_key)
    server.custom_route("/", ["GET"])(pages.visit)
    server.custom_route("/signin", ["GET"])(pages.start)
    server.custom_route(google_chat.PATH, ["POST"])(chat.receive)
    server.custom_route(way_in.callback, ["GET"])(pages.returned)
    server.custom_route("/signin/approve", ["POST"])(pages.decide)
    server.custom_route("/signin/withdraw", ["POST"])(pages.withdraw)
    server.custom_route("/signin/retire", ["POST"])(pages.retire)

    async def logo(request: Request) -> FileResponse:
        return FileResponse(LOGO / request.url.path[1:], headers={"Cache-Control": "public, max-age=86400"})

    for file in LOGO.iterdir():
        server.custom_route(f"/{file.name}", ["GET"])(logo)

    async def health(request: Request) -> PlainTextResponse:
        await pool.fetchval("SELECT 1")
        return PlainTextResponse("ok")

    server.custom_route("/health", ["GET"])(health)
    host = urlparse(base_url).netloc
    app = server.streamable_http_app(transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=[host], allowed_origins=[base_url]))
    telemetry.trace_requests(app)
    return app


def listen(app: Starlette, host: str, port: int) -> uvicorn.Server:
    """No access log: it would record sign-in codes from query strings, and Railway's edge already logs every
    request without them."""
    return uvicorn.Server(uvicorn.Config(app, host=host, port=port, proxy_headers=True, forwarded_allow_ips="*",
                                         log_config=None, access_log=False))


async def serve(config: Config) -> None:
    telemetry.log_as_json_lines()
    if config.traces_endpoint:
        telemetry.start_tracing(OTLPSpanExporter(), config.version)
    pool = await store.connect(config.database_url)
    app = create_app(pool, config.base_url, config.way_in, config.secret_key, Google(config.chat_apps),
                     config.chat_people)
    await listen(app, config.way_in.host, config.port).serve()


def main() -> None:
    asyncio.run(serve(Config.from_env()))
