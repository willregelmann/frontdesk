import asyncio
import base64
import hashlib
import itertools
import re
import secrets
import socket
import tempfile
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

import asyncpg
import httpx2
import pixeltable_pgserver
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from frontdesk import store, telemetry
from frontdesk.app import create_app, listen
from frontdesk.identity import Identity
from frontdesk.signin import GitHubApp, WayIn

_github_ids = itertools.count(1000)
LET_IN = range(1, 10_000)   # the GitHub accounts the desk lets in


@pytest.fixture(scope="session")
def postgres():
    server = pixeltable_pgserver.get_server(tempfile.mkdtemp(), cleanup_mode="delete")
    yield server
    server.cleanup()


_exported = InMemorySpanExporter()
telemetry.start_tracing(_exported, "test")


@pytest.fixture
def spans():
    """The spans finished while the test runs, once the tracer has flushed them."""
    _exported.clear()

    def finished():
        trace.get_tracer_provider().force_flush()
        return _exported.get_finished_spans()
    return finished


@pytest.fixture
async def pool(postgres):
    name = "t_" + secrets.token_hex(4)
    admin = await asyncpg.connect(postgres.get_uri())
    await admin.execute(f"CREATE DATABASE {name}")
    pool = await store.connect(postgres.get_uri(name))
    yield pool
    await pool.close()
    await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
    await admin.close()


@pytest.fixture
async def db(pool):
    async with pool.acquire() as connection:
        yield connection


async def person(db, name: str) -> Identity:
    return await Identity.sign_in(db, next(_github_ids), name)


class FakeGitHub(GitHubApp):
    """GitHub, at the edge of the process: a code is ``<login>:<github id>``."""

    def __init__(self):
        super().__init__("id", "secret", LET_IN)

    def authorize_url(self, state: str, redirect_uri: str) -> str:
        return f"https://github.example/authorize?state={state}"

    async def user(self, code: str, redirect_uri: str) -> tuple[int, str]:
        login, github_id = code.split(":")
        return int(github_id), login


@pytest.fixture
async def desk(pool):
    async with running(pool, FakeGitHub()) as desk:
        yield desk


@asynccontextmanager
async def running(pool, way_in: WayIn, **connected):
    """The whole server, listening on a local port, with a browser-like HTTP client. A real socket rather than an
    in-process transport, because event streams have to arrive while the request is still open."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    server = listen(create_app(pool, base, way_in, "test-secret", **connected), "127.0.0.1", port)
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        async with httpx2.AsyncClient(base_url=base) as http:
            yield Desk(base, http)
    finally:
        server.should_exit = True
        await serving


def browser(sent_to_github: httpx2.Response) -> dict:
    """What marks the browser that was sent to GitHub, as it sends it back. The client won't keep a Secure cookie over
    http, so it is carried by hand."""
    return {"Cookie": sent_to_github.headers["set-cookie"].split(";")[0]}


class Desk:
    def __init__(self, base, http):
        self.base, self.http = base, http

    async def register_client(self) -> dict:
        response = await self.http.post("/register", json={
            "redirect_uris": ["http://localhost:9999/callback"], "client_name": "Test client",
            "grant_types": ["authorization_code", "refresh_token"], "token_endpoint_auth_method": "none"})
        assert response.status_code == 201, response.text
        return response.json()

    async def sign_in(self, login: str, github_id: int, act_as: str = "self", new_name: str = "",
                      decision: str = "approve", **changed: str) -> httpx2.Response:
        """A client asks for authorization and the person goes through sign-in. Returns the last response:
        the redirect back to the client, or a page. ``changed`` replaces fields of the approval form."""
        page = await self.approval_page(login, github_id)
        return page if page.status_code != 200 else await self.decide(page, act_as, new_name, decision, **changed)

    async def approval_page(self, login: str, github_id: int) -> httpx2.Response:
        """A client asks for authorization and the person signs in with GitHub."""
        signin = await self.http.get(await self.authorize())
        assert signin.status_code == 302 and signin.headers["location"].startswith("https://github.example/")
        state = parse_qs(urlparse(signin.headers["location"]).query)["state"][0]
        return await self.http.get("/signin/github", params={"state": state, "code": f"{login}:{github_id}"},
                                   headers=browser(signin))

    async def approvals(self, login: str, github_id: int) -> httpx2.Response:
        """The person opens the desk's own address and signs in with GitHub."""
        signin = await self.http.get("/")
        state = parse_qs(urlparse(signin.headers["location"]).query)["state"][0]
        return await self.http.get("/signin/github", params={"state": state, "code": f"{login}:{github_id}"},
                                   headers=browser(signin))

    async def withdraw(self, page: httpx2.Response, *approvals: str) -> httpx2.Response:
        """The person ticks these approvals on the page and withdraws them."""
        visit, *_ = re.findall(r'<input type="hidden" name="visit" value="([^"]*)"', page.text)
        return await self.http.post("/signin/withdraw", data={"visit": visit, "approval": list(approvals)})

    async def retire(self, page: httpx2.Response, agent: str) -> httpx2.Response:
        """The person chooses the agent with this id on their page and retires it."""
        visit, *_ = re.findall(r'<input type="hidden" name="visit" value="([^"]*)"', page.text)
        return await self.http.post("/signin/retire", data={"visit": visit, "agent": agent})

    async def decide(self, page: httpx2.Response, act_as: str = "self", new_name: str = "",
                     decision: str = "approve", **changed: str) -> httpx2.Response:
        """The person answers the approval page."""
        fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', page.text))
        offered = re.search(rf'value="(agent:[0-9a-f-]+)" required> Your agent <b>{re.escape(act_as[6:])}</b>', page.text)
        if act_as.startswith("agent:") and offered:
            act_as = offered[1]
        return await self.http.post("/signin/approve", data={
            **fields, "as": act_as, "new_name": new_name, "runs_on": "laptop", "decision": decision, **changed})

    async def authorize(self) -> str:
        """A newly registered client asks for authorization. Returns where the person's browser is sent."""
        client = await self.register_client()
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.client, self.verifier = client, verifier
        authorize = await self.http.get("/authorize", params={
            "response_type": "code", "client_id": client["client_id"], "redirect_uri": "http://localhost:9999/callback",
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz", "scope": "frontdesk",
            "resource": f"{self.base}/mcp"})
        assert authorize.status_code == 302, authorize.text
        return authorize.headers["location"]

    async def token(self, approved: httpx2.Response) -> dict:
        assert approved.status_code == 302, approved.text
        code = parse_qs(urlparse(approved.headers["location"]).query)["code"][0]
        response = await self.http.post("/token", data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": "http://localhost:9999/callback",
            "client_id": self.client["client_id"], "code_verifier": self.verifier, "resource": f"{self.base}/mcp"})
        assert response.status_code == 200, response.text
        return response.json()

    async def access(self, login: str, github_id: int, act_as: str = "self", new_name: str = "") -> str:
        return (await self.token(await self.sign_in(login, github_id, act_as, new_name)))["access_token"]

    @asynccontextmanager
    async def mcp(self, access_token: str):
        http = httpx2.AsyncClient(base_url=self.base, headers={"Authorization": f"Bearer {access_token}"})
        async with http, Client(streamable_http_client(f"{self.base}/mcp", http_client=http)) as client:
            yield client
