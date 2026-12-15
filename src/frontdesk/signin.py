"""Sign-in: a person signs in with GitHub and approves an MCP client (docs/interfaces/SIGN_IN.md).

The desk is the OAuth authorization server its MCP clients use. A client's authorization request
sends the person here; they sign in with GitHub, choose who the client acts as (themselves, an agent
they answer for, or a new agent they name, which registers it), and the client gets a code for tokens.
Tokens go to the client's host and are kept here only as hashes.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Protocol
from urllib.parse import urlencode, urlparse
from uuid import UUID

import asyncpg
import httpx2
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from opentelemetry.trace import SpanKind, StatusCode
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from frontdesk.identity import Identity
from frontdesk.store import Refused, wake
from frontdesk.telemetry import tracer

log = logging.getLogger(__name__)

SCOPE = "frontdesk"
ACCESS_LIFETIME = timedelta(hours=1)
REFRESH_LIFETIME = timedelta(days=30)
CODE_LIFETIME = timedelta(minutes=5)
REQUEST_LIFETIME = timedelta(minutes=15)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _later(lifetime: timedelta) -> datetime:
    return datetime.now(UTC) + lifetime


class GitHub(Protocol):
    """Who GitHub says signed in."""

    def authorize_url(self, state: str, redirect_uri: str) -> str: ...

    async def user(self, code: str, redirect_uri: str) -> tuple[int, str]:
        """The GitHub user id and login the code was issued for. Raises Refused when GitHub won't say."""


class GitHubApp:
    def __init__(self, client_id: str, client_secret: str):
        self.client_id, self.client_secret = client_id, client_secret

    def authorize_url(self, state: str, redirect_uri: str) -> str:
        query = urlencode({"client_id": self.client_id, "redirect_uri": redirect_uri, "state": state, "scope": ""})
        return f"https://github.com/login/oauth/authorize?{query}"

    async def user(self, code: str, redirect_uri: str) -> tuple[int, str]:
        async with httpx2.AsyncClient(timeout=15) as http:
            token = await _call(http, "POST", "https://github.com/login/oauth/access_token",
                                headers={"Accept": "application/json"},
                                data={"client_id": self.client_id, "client_secret": self.client_secret,
                                      "code": code, "redirect_uri": redirect_uri})
            if "access_token" not in token:
                raise Refused(f"GitHub didn't confirm the sign-in: {token.get('error_description') or token}")
            user = await _call(http, "GET", "https://api.github.com/user", headers={
                "Authorization": f"Bearer {token['access_token']}", "Accept": "application/vnd.github+json"})
        if "id" not in user:
            raise Refused("GitHub didn't say who signed in")
        return int(user["id"]), str(user["login"])


async def _call(http: httpx2.AsyncClient, method: str, url: str, **request) -> dict:
    """One call to GitHub, as a client span of its own: no instrumentation package covers httpx2."""
    with tracer.start_as_current_span(method, kind=SpanKind.CLIENT, attributes={
            "http.request.method": method, "url.full": url, "server.address": urlparse(url).hostname}) as span:
        response = await http.request(method, url, **request)
        span.set_attribute("http.response.status_code", response.status_code)
        if response.is_error:
            span.set_attribute("error.type", str(response.status_code))
            span.set_status(StatusCode.ERROR)
        return response.json()


class Approvals:
    """The OAuth authorization server MCP clients use (the SDK's OAuthAuthorizationServerProvider). An approval lets
    one client act as one identity until it is withdrawn or runs out, and every code and token belongs to one."""

    def __init__(self, pool: asyncpg.Pool, base_url: str, resource: str):
        self.pool, self.base_url, self.resource = pool, base_url, resource

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        info = await self.pool.fetchval("SELECT info FROM oauth_clients WHERE client_id = $1", client_id)
        return OAuthClientInformationFull.model_validate_json(info) if info else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        await self.pool.execute("INSERT INTO oauth_clients (client_id, info) VALUES ($1, $2)",
                                client_info.client_id, client_info.model_dump_json())

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        request = secrets.token_urlsafe(24)
        await self.pool.execute(
            "INSERT INTO oauth_requests (id, client_id, params, expires_at) VALUES ($1, $2, $3, $4)",
            request, client.client_id, params.model_dump_json(), _later(REQUEST_LIFETIME))
        return f"{self.base_url}/signin?{urlencode({'request': request})}"

    async def request(self, request: str) -> tuple[OAuthClientInformationFull, AuthorizationParams] | None:
        row = await self.pool.fetchrow(
            "SELECT client_id, params FROM oauth_requests WHERE id = $1 AND expires_at > now()", request)
        if row is None:
            return None
        return await self.get_client(row["client_id"]), AuthorizationParams.model_validate_json(row["params"])

    async def acting(self, db: asyncpg.Connection) -> Identity:
        """Who the current request's client acts as, as its approval stands right now."""
        token = get_access_token()
        live = await self._live(db, token.token, "access") if token else None
        identity = await Identity.get(db, live["identity"]) if live else None
        if identity is None:
            raise Refused("this connection doesn't act as anyone listed: sign in again")
        return identity

    async def take(self, db: asyncpg.Connection, request: str) -> asyncpg.Record | None:
        """The pending request and the client that made it, used up: it can be answered once."""
        return await db.fetchrow(
            "DELETE FROM oauth_requests r USING oauth_clients c WHERE r.id = $1 AND r.expires_at > now() "
            "AND c.client_id = r.client_id RETURNING r.client_id, r.params, c.info", request)

    async def approve(self, db: asyncpg.Connection, taken: asyncpg.Record, identity: Identity) -> str:
        """Let the client act as ``identity``. Returns where to send the person's browser back to the client."""
        params = AuthorizationParams.model_validate_json(taken["params"])
        code = secrets.token_urlsafe(32)
        async with db.transaction():
            approval = await db.fetchval(
                "INSERT INTO oauth_approvals (client_id, identity) VALUES ($1, $2) RETURNING id",
                taken["client_id"], identity.id)
            await db.execute("INSERT INTO oauth_codes (hash, approval, params, expires_at) VALUES ($1, $2, $3, $4)",
                             _hash(code), approval, taken["params"], _later(CODE_LIFETIME))
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def deny(self, request: str) -> str | None:
        row = await self.pool.fetchrow("DELETE FROM oauth_requests WHERE id = $1 RETURNING params", request)
        if row is None:
            return None
        params = AuthorizationParams.model_validate_json(row["params"])
        return construct_redirect_uri(str(params.redirect_uri), error="access_denied", state=params.state)

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        row = await self.pool.fetchrow(
            "SELECT a.identity, c.params, c.expires_at FROM oauth_codes c JOIN oauth_approvals a ON a.id = c.approval "
            "WHERE c.hash = $1 AND a.client_id = $2 AND a.withdrawn_at IS NULL AND c.expires_at > now()",
            _hash(authorization_code), client.client_id)
        if row is None:
            return None
        params = AuthorizationParams.model_validate_json(row["params"])
        return AuthorizationCode(
            code=authorization_code, scopes=params.scopes or [SCOPE], expires_at=row["expires_at"].timestamp(),
            client_id=client.client_id, code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource or self.resource, subject=str(row["identity"]))

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        async with self.pool.acquire() as db, db.transaction():
            approval = await db.fetchval("DELETE FROM oauth_codes WHERE hash = $1 RETURNING approval",
                                         _hash(authorization_code.code))
            if approval is None:
                raise TokenError("invalid_grant", "that code has already been used")
            return await self._issue(db, approval, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        row = await self._live(self.pool, refresh_token, "refresh")
        if row is None or row["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=row["client_id"], scopes=list(row["scopes"]),
                            expires_at=int(row["expires_at"].timestamp()), resource=row["resource"],
                            subject=str(row["identity"]))

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        async with self.pool.acquire() as db, db.transaction():
            approval = await db.fetchval("DELETE FROM oauth_tokens WHERE hash = $1 RETURNING approval",
                                         _hash(refresh_token.token))
            if approval is None:
                raise TokenError("invalid_grant", "that refresh token has already been used")
            return await self._issue(db, approval, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = await self._live(self.pool, token, "access")
        if row is None:
            return None
        return AccessToken(token=token, client_id=row["client_id"], scopes=list(row["scopes"]),
                           expires_at=int(row["expires_at"].timestamp()), resource=row["resource"],
                           subject=str(row["identity"]))

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """Withdraw the approval the token belongs to, and with it every other token given under it."""
        async with self.pool.acquire() as db, db.transaction():
            identity = await db.fetchval(
                "UPDATE oauth_approvals SET withdrawn_at = now() WHERE withdrawn_at IS NULL "
                "AND id = (SELECT approval FROM oauth_tokens WHERE hash = $1) RETURNING identity", _hash(token.token))
            if identity is not None:
                await wake(db, str(identity))

    async def _live(self, db: asyncpg.Connection | asyncpg.Pool, token: str, kind: str) -> asyncpg.Record | None:
        """The token and who it acts as, while it hasn't run out, its approval stands and the identity is listed."""
        return await db.fetchrow(
            "SELECT t.scopes, t.resource, t.expires_at, a.client_id, a.identity FROM oauth_tokens t "
            "JOIN oauth_approvals a ON a.id = t.approval AND a.withdrawn_at IS NULL "
            "JOIN identities i ON i.id = a.identity AND i.left_at IS NULL "
            "WHERE t.hash = $1 AND t.kind = $2 AND t.expires_at > now()", _hash(token), kind)

    async def _issue(self, db: asyncpg.Connection, approval: UUID, scopes: list[str],
                     resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        await db.executemany(
            "INSERT INTO oauth_tokens (hash, kind, approval, scopes, resource, expires_at) "
            "VALUES ($1, $2, $3, $4, $5, $6)",
            [(_hash(access), "access", approval, scopes, resource or self.resource, _later(ACCESS_LIFETIME)),
             (_hash(refresh), "refresh", approval, scopes, resource or self.resource, _later(REFRESH_LIFETIME))])
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=int(ACCESS_LIFETIME.total_seconds()),
                          scope=" ".join(scopes), refresh_token=refresh)


class Pages:
    """The pages a person sees: sign in with GitHub, then approve the client."""

    def __init__(self, approvals: Approvals, github: GitHub, secret: str):
        self.approvals, self.github, self.secret = approvals, github, secret.encode()

    @property
    def _callback(self) -> str:
        return f"{self.approvals.base_url}/signin/github"

    def _sign(self, *parts: str) -> str:
        """Binds the approval form to the person GitHub vouched for; the pending request itself runs out."""
        return hmac.new(self.secret, "\n".join(parts).encode(), hashlib.sha256).hexdigest()

    async def start(self, request: Request) -> Response:
        pending = request.query_params.get("request", "")
        if await self.approvals.request(pending) is None:
            return _failed("that sign-in has expired: start again from your MCP client")
        return RedirectResponse(self.github.authorize_url(pending, self._callback), status_code=302)

    async def github_returned(self, request: Request) -> Response:
        pending, code = request.query_params.get("state", ""), request.query_params.get("code")
        found = await self.approvals.request(pending)
        if found is None:
            return _failed("that sign-in has expired: start again from your MCP client")
        if not code:
            return _failed(f"GitHub didn't sign you in: {request.query_params.get('error', 'no code')}")
        try:
            github_id, login = await self.github.user(code, self._callback)
            async with self.approvals.pool.acquire() as db:
                person = await Identity.sign_in(db, github_id, login)
                agents = await person.agents(db)
        except Refused as refusal:
            return _failed(str(refusal))
        return self._approval_page(pending, found[0], person, agents)

    def _approval_page(self, pending: str, client: OAuthClientInformationFull, person: Identity,
                       agents: list[Identity], error: str = "") -> Response:
        signature = self._sign(pending, str(person.id))
        choices = [("self", f"You, <b>{html.escape(person.name)}</b>", True)]
        choices += [(f"agent:{a.id}", f"Your agent <b>{html.escape(a.name)}</b>", False) for a in agents]
        options = "".join(
            f'<label class="choice"><input type="radio" name="as" value="{value}"{" checked" if checked else ""}> '
            f"{label}</label>" for value, label, checked in choices)
        options += ('<label class="choice"><input type="radio" name="as" value="new"> A new agent named '
                    '<input name="new_name" placeholder="ash" pattern="[a-z0-9][a-z0-9_-]{0,39}" '
                    'aria-label="New agent name">, answering to you</label>')
        client_name = html.escape(client.client_name or "An MCP client")
        body = f"""
<h1>Approve {client_name}</h1>
<p>{client_name} wants to use Front Desk. Choose who it acts as. What it is given goes to the program
that runs it, never to the model, and never appears on this page.</p>
{f'<p class="error">{html.escape(error)}</p>' if error else ''}
<form method="post" action="/signin/approve">
  <input type="hidden" name="request" value="{html.escape(pending)}">
  <input type="hidden" name="person" value="{person.id}">
  <input type="hidden" name="signature" value="{signature}">
  <fieldset><legend>Acts as</legend>{options}</fieldset>
  <button name="decision" value="approve">Approve</button>
  <button name="decision" value="deny" class="quiet">Deny</button>
</form>"""
        return HTMLResponse(_page("Approve a client", body))

    async def decide(self, request: Request) -> Response:
        form = await request.form()
        pending, person_id = str(form.get("request", "")), str(form.get("person", ""))
        if not hmac.compare_digest(str(form.get("signature", "")), self._sign(pending, person_id)):
            return _failed("that approval was changed: start again from your MCP client")
        if form.get("decision") != "approve":
            back = await self.approvals.deny(pending)
            return RedirectResponse(back, status_code=302) if back else _failed("nothing was approved")
        async with self.approvals.pool.acquire() as db:
            person = await Identity.get(db, UUID(person_id))
            if person is None:
                return _failed("you are no longer listed")
            try:
                # One transaction: a new agent is registered only if the approval goes through, and a choice that is
                # refused leaves the request to be answered again.
                async with db.transaction():
                    taken = await self.approvals.take(db, pending)
                    if taken is None:
                        return _failed("that approval has expired: start again from your MCP client")
                    acting = await self._chosen(db, person, str(form.get("as", "")), str(form.get("new_name", "")))
                    back = await self.approvals.approve(db, taken, acting)
            except Refused as refusal:
                client = OAuthClientInformationFull.model_validate_json(taken["info"])
                return self._approval_page(pending, client, person, await person.agents(db), str(refusal))
        return RedirectResponse(back, status_code=302)

    async def _chosen(self, db: asyncpg.Connection, person: Identity, choice: str, new_name: str) -> Identity:
        """Who the person chose for the client to act as. Choosing a new agent registers it."""
        if choice == "self":
            return person
        if choice == "new":
            return await person.register_agent(db, new_name)
        for agent in await person.agents(db):
            if choice == f"agent:{agent.id}":
                return agent
        raise Refused("you don't answer for that agent" if choice.startswith("agent:")
                      else "choose who the client acts as")


def _failed(reason: str) -> Response:
    log.info("sign-in not completed: %s", reason)
    body = (f"<h1>Sign-in couldn't be completed</h1><p>{html.escape(reason)}</p>"
            "<p>Nothing was given to the client.</p>")
    return HTMLResponse(_page("Sign-in failed", body), status_code=400)


def _page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Front Desk</title>
<style>
:root{{color-scheme:light dark;--ink:light-dark(#10131a,#e6e8ee);--bg:light-dark(#fff,#0f1217);--pru:light-dark(#0b4f8a,#79b2ff);--car:light-dark(#c1121f,#ff5c66);--rule:light-dark(#d9dce3,#2a2f3a)}}
body{{margin:0;background:var(--bg);color:var(--ink);font:17px/1.6 Georgia,serif}}
main{{max-width:34em;margin:0 auto;padding:48px 20px}}
h1{{font-size:34px;line-height:1.1;margin:0 0 16px}}
fieldset{{border:1px solid var(--rule);border-radius:8px;padding:12px 16px;margin:20px 0}}
.choice{{display:block;padding:10px 0;border-bottom:1px solid var(--rule)}}.choice:last-child{{border:0}}
input[name=new_name]{{font:inherit;font-size:16px;padding:4px 8px;width:9em}}
button{{font:inherit;padding:10px 20px;border-radius:6px;border:1px solid var(--pru);background:var(--pru);color:var(--bg);min-height:44px}}
button.quiet{{background:none;color:var(--pru);margin-left:8px}}
.error{{color:var(--car)}}
</style></head><body><main>{body}</main></body></html>"""
