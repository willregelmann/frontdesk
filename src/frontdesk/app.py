"""The Front Desk server: the MCP tools at /mcp, sign-in at /signin, a person's approvals at /, one Postgres database."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Container
from dataclasses import dataclass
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
from starlette.responses import PlainTextResponse

from frontdesk import store, telemetry, tools
from frontdesk.deliver import Arrivals
from frontdesk.events import Events
from frontdesk.signin import SCOPE, Approvals, GitHub, GitHubApp, Pages


@dataclass(frozen=True)
class Config:
    database_url: str
    base_url: str
    github_client_id: str
    github_client_secret: str
    github_allowed_ids: frozenset[int]
    secret_key: str
    port: int = 8000
    traces_endpoint: str | None = None
    version: str | None = None

    @classmethod
    def from_env(cls) -> Config:
        return cls(database_url=os.environ["DATABASE_URL"], base_url=os.environ["BASE_URL"].rstrip("/"),
                   github_client_id=os.environ["GITHUB_CLIENT_ID"],
                   github_client_secret=os.environ["GITHUB_CLIENT_SECRET"],
                   github_allowed_ids=frozenset(int(id) for id in os.environ["GITHUB_ALLOWED_IDS"].split(",")),
                   secret_key=os.environ["SECRET_KEY"], port=int(os.environ.get("PORT", "8000")),
                   traces_endpoint=os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"),
                   version=os.environ.get("OTEL_SERVICE_VERSION"))


def create_app(pool: asyncpg.Pool, base_url: str, github: GitHub, allowed: Container[int],
               secret_key: str) -> Starlette:
    resource = f"{base_url}/mcp"
    approvals = Approvals(pool, base_url, resource)
    auth = AuthSettings(issuer_url=base_url, resource_server_url=resource, validate_token_resource=True,
                        client_registration_options=ClientRegistrationOptions(
                            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
                        revocation_options=RevocationOptions(enabled=True), required_scopes=[SCOPE])
    arrivals = Arrivals(pool)
    server = MCPServer("frontdesk", instructions=tools.INSTRUCTIONS, auth_server_provider=approvals, auth=auth,
                       extensions=[Events(pool, arrivals, approvals)], middleware=[telemetry.Refusals()],
                       lifespan=arrivals.running)
    tools.register(server, pool, approvals)
    pages = Pages(approvals, github, allowed, secret_key)
    server.custom_route("/", ["GET"])(pages.visit)
    server.custom_route("/signin", ["GET"])(pages.start)
    server.custom_route("/signin/github", ["GET"])(pages.github_returned)
    server.custom_route("/signin/approve", ["POST"])(pages.decide)
    server.custom_route("/signin/withdraw", ["POST"])(pages.withdraw)
    server.custom_route("/signin/retire", ["POST"])(pages.retire)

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
    app = create_app(pool, config.base_url, GitHubApp(config.github_client_id, config.github_client_secret),
                     config.github_allowed_ids, config.secret_key)
    await listen(app, "0.0.0.0", config.port).serve()


def main() -> None:
    asyncio.run(serve(Config.from_env()))
