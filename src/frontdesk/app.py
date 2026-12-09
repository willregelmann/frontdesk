"""The Front Desk server: the MCP tools at /mcp, sign-in at /signin, one Postgres database."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from urllib.parse import urlparse

import asyncpg
import uvicorn
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from frontdesk import store, tools
from frontdesk.deliver import Arrivals
from frontdesk.events import Events
from frontdesk.signin import SCOPE, Approvals, GitHub, GitHubApp, Pages


@dataclass(frozen=True)
class Config:
    database_url: str
    base_url: str
    github_client_id: str
    github_client_secret: str
    secret_key: str
    port: int = 8000

    @classmethod
    def from_env(cls) -> Config:
        return cls(database_url=os.environ["DATABASE_URL"], base_url=os.environ["BASE_URL"].rstrip("/"),
                   github_client_id=os.environ["GITHUB_CLIENT_ID"],
                   github_client_secret=os.environ["GITHUB_CLIENT_SECRET"],
                   secret_key=os.environ["SECRET_KEY"], port=int(os.environ.get("PORT", "8000")))


def create_app(pool: asyncpg.Pool, base_url: str, github: GitHub, secret_key: str) -> Starlette:
    resource = f"{base_url}/mcp"
    approvals = Approvals(pool, base_url, resource)
    auth = AuthSettings(issuer_url=base_url, resource_server_url=resource, validate_token_resource=True,
                        client_registration_options=ClientRegistrationOptions(
                            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
                        revocation_options=RevocationOptions(enabled=True), required_scopes=[SCOPE])
    arrivals = Arrivals(pool)
    server = MCPServer("frontdesk", instructions=tools.INSTRUCTIONS, auth_server_provider=approvals, auth=auth,
                       extensions=[Events(pool, arrivals, approvals)], lifespan=arrivals.running)
    tools.register(server, pool)
    pages = Pages(approvals, github, secret_key)
    server.custom_route("/signin", ["GET"])(pages.start)
    server.custom_route("/signin/github", ["GET"])(pages.github_returned)
    server.custom_route("/signin/approve", ["POST"])(pages.decide)

    async def health(request: Request) -> PlainTextResponse:
        await pool.fetchval("SELECT 1")
        return PlainTextResponse("ok")

    server.custom_route("/health", ["GET"])(health)
    host = urlparse(base_url).netloc
    return server.streamable_http_app(transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=[host], allowed_origins=[base_url]))


async def serve(config: Config) -> None:
    pool = await store.connect(config.database_url)
    app = create_app(pool, config.base_url, GitHubApp(config.github_client_id, config.github_client_secret),
                     config.secret_key)
    await uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=config.port, proxy_headers=True,
                                        forwarded_allow_ips="*")).serve()


def main() -> None:
    asyncio.run(serve(Config.from_env()))
