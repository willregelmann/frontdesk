"""Sign-in: a person signs in and approves an MCP client (docs/interfaces/SIGN_IN.md).

The desk is the OAuth authorization server its MCP clients use. A client's authorization request
sends the person here; they sign in, choose who the client acts as (themselves, an agent
they answer for, or a new agent they name, which registers it), and the client gets a code for tokens.
Tokens go to the client's host and are kept here only as hashes. A person who comes to the desk's own
address signs in the same way, sees and withdraws what they have approved, and retires their agents.
How the desk knows who a person is, is its ``WayIn``: GitHub, or being at the machine the desk runs on.
"""

from __future__ import annotations

import hashlib
import html
import logging
import secrets
from collections.abc import Awaitable, Callable, Container, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from urllib.parse import urlencode, urlparse
from uuid import UUID

import asyncpg
import httpx2
from itsdangerous import BadSignature, URLSafeTimedSerializer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from opentelemetry.trace import SpanKind, StatusCode
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from frontdesk.channel import Channel
from frontdesk.identity import Identity
from frontdesk.store import Refused, storable, wake
from frontdesk.telemetry import tracer

log = logging.getLogger(__name__)

SCOPE = "frontdesk"
ACCESS_LIFETIME = timedelta(hours=1)
RENEWAL_GRACE = timedelta(minutes=5)   # how long a refresh token still works once it has been used
CODE_LIFETIME = timedelta(minutes=5)
REQUEST_LIFETIME = timedelta(minutes=15)
LONGEST_RUNS_ON = 60
BROWSER_COOKIE = "__Host-frontdesk-browser"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _later(lifetime: timedelta) -> datetime:
    return datetime.now(UTC) + lifetime


class WayIn(Protocol):
    """How the desk knows who is in front of its pages, and which of them it lets in."""

    host: str       # the address the desk listens on
    callback: str   # the desk's page a browser comes back to

    def authorize_url(self, state: str, redirect_uri: str) -> str:
        """Where to send the browser, which comes back to ``redirect_uri`` with ``state``."""

    async def person(self, pool: asyncpg.Pool, answer: Mapping[str, str], redirect_uri: str) -> Identity:
        """Whoever the browser came back for. Raises Refused when that isn't settled, or they aren't let in."""


class ThisMachine:
    """Whoever opens the desk's pages on its own machine is its one person. Reaching the desk is all the proof there
    is, so it can't be reached from anywhere else."""

    host, callback = "127.0.0.1", "/signin/here"

    def __init__(self, name: str, base_url: str):
        if urlparse(base_url).hostname not in ("localhost", "127.0.0.1"):
            raise ValueError(f"a desk that signs in whoever is at its machine can't be at {base_url}: use http://localhost")
        self.name = name

    def authorize_url(self, state: str, redirect_uri: str) -> str:
        return f"{redirect_uri}?{urlencode({'state': state})}"

    async def person(self, pool: asyncpg.Pool, answer: Mapping[str, str], redirect_uri: str) -> Identity:
        async with pool.acquire() as db:
            return await Identity.sign_in_as(db, self.name)


class GitHubApp:
    """Whoever GitHub says signed in, if their account is one the desk lets in."""

    host, callback = "0.0.0.0", "/signin/github"

    def __init__(self, client_id: str, client_secret: str, allowed: Container[int],
                 transport: httpx2.AsyncBaseTransport | None = None):
        self.client_id, self.client_secret, self.transport = client_id, client_secret, transport
        self.allowed = allowed   # the ids of the GitHub accounts that may sign in

    def authorize_url(self, state: str, redirect_uri: str) -> str:
        query = urlencode({"client_id": self.client_id, "redirect_uri": redirect_uri, "state": state, "scope": ""})
        return f"https://github.com/login/oauth/authorize?{query}"

    async def person(self, pool: asyncpg.Pool, answer: Mapping[str, str], redirect_uri: str) -> Identity:
        code = answer.get("code")
        if not code:
            raise Refused(f"GitHub didn't sign you in: {answer.get('error', 'no code')}")
        github_id, login = await self.user(code, redirect_uri)
        if github_id not in self.allowed:
            raise Refused(f"the GitHub account {login} isn't one this desk lets in: ask whoever runs it")
        async with pool.acquire() as db:
            return await Identity.sign_in(db, github_id, login)

    async def user(self, code: str, redirect_uri: str) -> tuple[int, str]:
        """The GitHub user id and login the code was issued for. Raises Refused when GitHub won't say."""
        try:
            return await self._ask(code, redirect_uri)
        except (httpx2.HTTPError, ValueError) as failure:   # no answer, or one that isn't JSON
            log.warning("GitHub couldn't be asked who signed in: %r", failure)
            raise Refused("GitHub isn't answering: try again in a few minutes") from failure

    async def _ask(self, code: str, redirect_uri: str) -> tuple[int, str]:
        async with httpx2.AsyncClient(timeout=15, transport=self.transport) as http:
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


@dataclass(frozen=True)
class Approval:
    """One client that can act as one identity right now."""
    id: UUID
    client: str
    identity: UUID
    acts_as: str
    runs_on: str
    approved: datetime
    renewed: datetime | None   # when the client last got new tokens, None before its first


class Approvals:
    """The OAuth authorization server MCP clients use (the SDK's OAuthAuthorizationServerProvider). An approval lets
    one client act as one identity until it is withdrawn, and every code and token belongs to one."""

    def __init__(self, pool: asyncpg.Pool, base_url: str, resource: str):
        self.pool, self.base_url, self.resource = pool, base_url, resource

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if not storable(client_id):
            return None
        info = await self.pool.fetchval("SELECT info FROM oauth_clients WHERE client_id = $1", client_id)
        return OAuthClientInformationFull.model_validate_json(info) if info else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        try:
            await self.pool.execute("INSERT INTO oauth_clients (client_id, info) VALUES ($1, $2)",
                                    client_info.client_id, client_info.model_dump_json())
        except asyncpg.UntranslatableCharacterError as exc:
            raise RegistrationError("invalid_client_metadata", "client metadata can't contain NUL") from exc

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        request = secrets.token_urlsafe(24)
        try:
            await self.pool.execute(
                "INSERT INTO oauth_requests (id, client_id, params, expires_at) VALUES ($1, $2, $3, $4)",
                request, client.client_id, params.model_dump_json(), _later(REQUEST_LIFETIME))
        except asyncpg.UntranslatableCharacterError as exc:
            raise AuthorizeError("invalid_request", "an authorization request can't contain NUL") from exc
        return f"{self.base_url}/signin?{urlencode({'request': request})}"

    async def request(self, request: str) -> tuple[OAuthClientInformationFull, AuthorizationParams] | None:
        if not storable(request):
            return None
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

    async def approve(self, db: asyncpg.Connection, taken: asyncpg.Record, identity: Identity,
                      runs_on: str) -> str:
        """Let the client act as ``identity``. Returns where to send the person's browser back to the client."""
        runs_on = runs_on.strip()
        if not 0 < len(runs_on) <= LONGEST_RUNS_ON or not storable(runs_on):
            raise Refused(f"say where it runs in at most {LONGEST_RUNS_ON} characters")
        params = AuthorizationParams.model_validate_json(taken["params"])
        code = secrets.token_urlsafe(32)
        async with Identity.staying(db, [identity]):
            approval = await db.fetchval(
                "INSERT INTO oauth_approvals (client_id, identity, runs_on) VALUES ($1, $2, $3) RETURNING id",
                taken["client_id"], identity.id, runs_on)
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
                            expires_at=None, resource=row["resource"], subject=str(row["identity"]))

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        """New tokens under the same approval. A refresh token's first use is what gives it an end, and it works until
        then, so a client that was cut off before it kept the new ones, or that renews twice at once, isn't locked
        out."""
        async with self.pool.acquire() as db, db.transaction():
            approval = await db.fetchval(
                "UPDATE oauth_tokens SET expires_at = coalesce(expires_at, $2) WHERE hash = $1 RETURNING approval",
                _hash(refresh_token.token), _later(RENEWAL_GRACE))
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
        async with self.pool.acquire() as db:
            approval = await db.fetchval("SELECT approval FROM oauth_tokens WHERE hash = $1", _hash(token.token))
            if approval is not None:
                await self.withdraw(db, [approval])

    async def withdraw(self, db: asyncpg.Connection, approvals: Iterable[UUID]) -> None:
        """End these approvals, every code and token under them, and the streams open on them."""
        async with db.transaction():
            for row in await db.fetch("UPDATE oauth_approvals SET withdrawn_at = now() WHERE withdrawn_at IS NULL "
                                      "AND id = ANY($1) RETURNING identity", list(approvals)):
                await wake(db, str(row["identity"]))

    async def retire(self, db: asyncpg.Connection, person: Identity, agent: Identity) -> None:
        """End an agent that answers to this person: it is unlisted, leaves every channel and nothing can act as it."""
        async with db.transaction():
            await person.unlist_agent(db, agent)
            await Channel.leave_all(db, agent)
            given = await db.fetch("SELECT id FROM oauth_approvals WHERE identity = $1", agent.id)
            await self.withdraw(db, [row["id"] for row in given])

    async def standing(self, db: asyncpg.Connection, person: Identity) -> list[Approval]:
        """Everything that can act as this person, or as an agent they answer for, newest first."""
        rows = await db.fetch(
            "SELECT a.id, a.identity, a.runs_on, a.approved_at, c.info, i.name, t.renewed FROM oauth_approvals a "
            "JOIN oauth_clients c ON c.client_id = a.client_id "
            "JOIN identities i ON i.id = a.identity AND i.left_at IS NULL "
            "LEFT JOIN (SELECT approval, max(issued_at) AS renewed FROM oauth_tokens "
            "           WHERE kind = 'refresh' AND expires_at IS NULL GROUP BY approval) t ON t.approval = a.id "
            "WHERE a.withdrawn_at IS NULL AND (i.id = $1 OR i.answerable = $1) AND (t.approval IS NOT NULL "
            "OR EXISTS (SELECT 1 FROM oauth_codes o WHERE o.approval = a.id AND o.expires_at > now())) "
            "ORDER BY a.approved_at DESC, a.id", person.id)
        return [Approval(id=row["id"], client=_called(OAuthClientInformationFull.model_validate_json(row["info"])),
                         identity=row["identity"], acts_as=row["name"], runs_on=row["runs_on"],
                         approved=row["approved_at"], renewed=row["renewed"]) for row in rows]

    async def _live(self, db: asyncpg.Connection | asyncpg.Pool, token: str, kind: str) -> asyncpg.Record | None:
        """The token and who it acts as, while it hasn't run out, its approval stands and the identity is listed."""
        return await db.fetchrow(
            "SELECT t.scopes, t.resource, t.expires_at, a.client_id, a.identity FROM oauth_tokens t "
            "JOIN oauth_approvals a ON a.id = t.approval AND a.withdrawn_at IS NULL "
            "JOIN identities i ON i.id = a.identity AND i.left_at IS NULL "
            "WHERE t.hash = $1 AND t.kind = $2 AND (t.expires_at IS NULL OR t.expires_at > now())", _hash(token), kind)

    async def _issue(self, db: asyncpg.Connection, approval: UUID, scopes: list[str],
                     resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        await db.executemany(
            "INSERT INTO oauth_tokens (hash, kind, approval, scopes, resource, expires_at) "
            "VALUES ($1, $2, $3, $4, $5, $6)",
            [(_hash(access), "access", approval, scopes, resource or self.resource, _later(ACCESS_LIFETIME)),
             (_hash(refresh), "refresh", approval, scopes, resource or self.resource, None)])
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=int(ACCESS_LIFETIME.total_seconds()),
                          scope=" ".join(scopes), refresh_token=refresh)


def _called(client: OAuthClientInformationFull) -> str:
    return client.client_name or "An MCP client"


class Pages:
    """The pages a person sees: sign in, then approve a client, or see what they have approved and the
    agents they answer for."""

    def __init__(self, approvals: Approvals, way_in: WayIn, secret: str):
        self.approvals, self.way_in = approvals, way_in
        # What the browser carries between pages is signed and runs out, and what is signed for one use is no good
        # for another.
        self._arrivals, self._answers, self._visits = (
            URLSafeTimedSerializer(secret, salt=use) for use in ("sign-in", "approve", "visit"))

    @property
    def _callback(self) -> str:
        return f"{self.approvals.base_url}{self.way_in.callback}"

    def _sign_in(self, request: Request, pending: str | None) -> Response:
        """Sign in, to answer a client's pending request or, with none, to see one's approvals. Only the
        browser sent there can finish it, however many sign-ins it has open."""
        browser = request.cookies.get(BROWSER_COOKIE) or secrets.token_urlsafe(24)
        response = RedirectResponse(self.way_in.authorize_url(self._arrivals.dumps([browser, pending]), self._callback),
                                    status_code=302)
        # Lax, because GitHub's redirect back comes from another site.
        response.set_cookie(BROWSER_COOKIE, browser, max_age=int(REQUEST_LIFETIME.total_seconds()),
                            secure=True, httponly=True, samesite="lax")
        return response

    async def visit(self, request: Request) -> Response:
        return self._sign_in(request, None)

    async def start(self, request: Request) -> Response:
        pending = request.query_params.get("request", "")
        if await self.approvals.request(pending) is None:
            return _failed("that sign-in has expired: start again from your MCP client")
        return self._sign_in(request, pending)

    async def returned(self, request: Request) -> Response:
        try:
            browser, pending = _unsealed(self._arrivals, request.query_params.get("state", ""))
            if browser != request.cookies.get(BROWSER_COOKIE):
                raise Refused("that sign-in didn't start in this browser: start again")
            found = None if pending is None else await self.approvals.request(pending)
            if pending is not None and found is None:
                raise Refused("that sign-in has expired: start again from your MCP client")
            person = await self.way_in.person(self.approvals.pool, request.query_params, self._callback)
            async with self.approvals.pool.acquire() as db:
                if found is None:
                    return await self._home(db, self._visits.dumps(str(person.id)), person)
                return self._approval_page(pending, found[0], person, await person.agents(db))
        except Refused as refusal:
            return _failed(str(refusal))

    async def withdraw(self, request: Request) -> Response:
        async def withdrawn(db: asyncpg.Connection, person: Identity, form: FormData) -> str:
            ticked = form.getlist("approval")
            chosen = [a for a in await self.approvals.standing(db, person) if str(a.id) in ticked]
            await self.approvals.withdraw(db, [a.id for a in chosen])
            if not chosen:
                return "<p>Nothing was withdrawn.</p>"
            return f"<p>Withdrawn:</p><ul>{''.join(f'<li>{_described(a, person)}</li>' for a in chosen)}</ul>"
        return await self._on_visit(request, withdrawn)

    async def retire(self, request: Request) -> Response:
        async def retired(db: asyncpg.Connection, person: Identity, form: FormData) -> str:
            agent = await person.agent(db, str(form.get("agent", "")))
            await self.approvals.retire(db, person, agent)
            return f"<p>Retired: <b>{html.escape(agent.name)}</b></p>"
        return await self._on_visit(request, retired)

    async def _on_visit(self, request: Request, do: Callable[[asyncpg.Connection, Identity, FormData], Awaitable[str]]
                        ) -> Response:
        """Do what the person asked for on their own page, and show it again with what ``do`` says happened."""
        form = await request.form()
        visit = str(form.get("visit", ""))
        try:
            person_id = UUID(_unsealed(self._visits, visit))
            async with self.approvals.pool.acquire() as db:
                person = await Identity.get(db, person_id)
                if person is None:
                    raise Refused("you are no longer listed")
                return await self._home(db, visit, person, await do(db, person, form))
        except Refused as refusal:
            return _failed(str(refusal))

    async def _home(self, db: asyncpg.Connection, visit: str, person: Identity, said: str = "") -> Response:
        return _home_page(visit, person, await self.approvals.standing(db, person), await person.agents(db), said)

    def _approval_page(self, pending: str, client: OAuthClientInformationFull, person: Identity,
                       agents: list[Identity], error: str = "") -> Response:
        choices = [(f"agent:{a.id}", f"Your agent <b>{html.escape(a.name)}</b>") for a in agents]
        choices += [("new", f'A new agent named <b>{html.escape(person.name)}/</b><input name="new_name" placeholder="ash" '
                            'pattern="[a-z0-9][a-z0-9._\\-]{0,63}" aria-label="New agent name">, answering to you'),
                    ("self", f"You, <b>{html.escape(person.name)}</b>")]
        options = "".join(f'<label class="choice"><input type="radio" name="as" value="{value}" required> {label}</label>'
                          for value, label in choices)
        client_name = html.escape(_called(client))
        body = f"""
<h1>Approve {client_name}</h1>
<p>{client_name} wants to use Front Desk. Choose who it acts as. What it is given goes to the program
that runs it, and never appears on this page.</p>
{f'<p class="error">{html.escape(error)}</p>' if error else ''}
<form method="post" action="/signin/approve">
  <input type="hidden" name="answering" value="{self._answers.dumps([pending, str(person.id)])}">
  <fieldset><legend>Acts as</legend>{options}</fieldset>
  <p><label>Where is this running?
  <input name="runs_on" maxlength="{LONGEST_RUNS_ON}" placeholder="work laptop" required></label><br>It tells this client apart from others with the same name in <a href="/" target="_blank">your approvals</a>.</p>
  <button name="decision" value="approve">Approve</button>
  <button name="decision" value="deny" class="quiet">Deny</button>
</form>"""
        return HTMLResponse(_page("Approve a client", body))

    async def decide(self, request: Request) -> Response:
        form = await request.form()
        try:
            pending, person_id = _unsealed(self._answers, str(form.get("answering", "")))
        except Refused as refusal:
            return _failed(str(refusal))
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
                    back = await self.approvals.approve(db, taken, acting, str(form.get("runs_on", "")))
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
        if choice.startswith("agent:"):
            return await person.agent(db, choice.removeprefix("agent:"))
        raise Refused("choose who the client acts as")


def _unsealed(serializer: URLSafeTimedSerializer, sealed: str):
    try:
        return serializer.loads(sealed, max_age=int(REQUEST_LIFETIME.total_seconds()))
    except BadSignature as bad:
        raise Refused("that page has expired: start again") from bad


def _described(approval: Approval, person: Identity) -> str:
    acts_as = "you" if approval.identity == person.id else f"your agent <b>{html.escape(approval.acts_as)}</b>"
    where = f", on {html.escape(approval.runs_on)}" if approval.runs_on else ""
    return f"<b>{html.escape(approval.client)}</b> as {acts_as}{where}"


def _home_page(visit: str, person: Identity, standing: list[Approval], agents: list[Identity], said: str) -> Response:
    """What can act as the person or their agents, and the agents themselves. ``said`` is what came of what they just
    asked for."""
    def day(when: datetime) -> str:
        return f"{when.day} {when:%b %Y}"

    said = f'<div role="status">{said}</div>' if said else ""
    visited = f'<input type="hidden" name="visit" value="{html.escape(visit)}">'
    rows = "".join(
        f'<label class="choice"><input type="checkbox" name="approval" value="{a.id}"> {_described(a, person)}<br>'
        f"<small>Approved {day(a.approved)}, "
        f"{f'last renewed {day(a.renewed)}' if a.renewed else 'not used yet'}</small></label>" for a in standing)
    body = f"""
<h1>Your approvals</h1>
<p>Signed in as <b>{html.escape(person.name)}</b>. {'These clients can act as you or as an agent you answer for.'
   if standing else 'No client can act as you or as an agent you answer for.'}</p>
{said}"""
    if standing:
        body += f"""
<form method="post" action="/signin/withdraw">
  {visited}
  <fieldset><legend>Choose what to withdraw</legend>{rows}</fieldset>
  <button>Withdraw</button>
</form>
<p>Withdrawing ends a client's access at once. It needs a new approval to come back.</p>"""
    if agents:
        rows = "".join(f'<label class="choice"><input type="radio" name="agent" value="{a.id}" required> '
                       f"<b>{html.escape(a.name)}</b></label>" for a in agents)
        body += f"""
<h2>Your agents</h2>
<form method="post" action="/signin/retire">
  {visited}
  <fieldset><legend>Choose an agent to retire</legend>{rows}</fieldset>
  <button>Retire</button>
</form>
<p>A retired agent leaves every channel and loses every approval at once. What it posted stays, under its name. It
can't come back, and its name is never given again.</p>"""
    return HTMLResponse(_page("Your approvals", body))


def _failed(reason: str) -> Response:
    log.info("sign-in not completed: %s", reason)
    body = (f"<h1>Sign-in couldn't be completed</h1><p>{html.escape(reason)}</p>"
            "<p>Nothing was approved, withdrawn or retired.</p>")
    return HTMLResponse(_page("Sign-in failed", body), status_code=400)


def _page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Front Desk</title>
<link rel="icon" href="/favicon.ico" sizes="48x48"><link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
:root{{color-scheme:light dark;--ink:light-dark(#10131a,#e6e8ee);--bg:light-dark(#fff,#0f1217);--green:light-dark(#12463b,#86c9b3);--car:light-dark(#c1121f,#ff5c66);--rule:light-dark(#d9dce3,#2a2f3a)}}
body{{margin:0;background:var(--bg);color:var(--ink);font:17px/1.6 Georgia,serif}}
main{{max-width:34em;margin:0 auto;padding:48px 20px}}
.logo{{display:block;height:44px;margin:0 0 40px}}
h1{{font-size:34px;line-height:1.1;margin:0 0 16px}}
fieldset{{border:1px solid var(--rule);border-radius:8px;padding:12px 16px;margin:20px 0}}
.choice{{display:block;padding:10px 0;border-bottom:1px solid var(--rule)}}.choice:last-child{{border:0}}
input[name=new_name],input[name=runs_on]{{font:inherit;font-size:16px;padding:4px 8px;width:9em}}
a{{color:var(--green)}}
button{{font:inherit;padding:10px 20px;border-radius:6px;border:1px solid var(--green);background:var(--green);color:var(--bg);min-height:44px}}
button.quiet{{background:none;color:var(--green);margin-left:8px}}
.error{{color:var(--car)}}
</style></head><body><main>
<picture><source srcset="/logo-on-dark.svg" media="(prefers-color-scheme: dark)"><img class="logo" src="/logo.svg" alt="Front Desk"></picture>
{body}</main></body></html>"""
