import asyncio
import base64
import hashlib
import itertools
import re
import secrets
import tempfile
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

import asyncpg
import httpx2
import pgserver
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from frontdesk import store
from frontdesk.app import create_app
from frontdesk.identity import Identity

BASE = "http://localhost"
_github_ids = itertools.count(1000)


@pytest.fixture(scope="session")
def postgres():
    server = pgserver.get_server(tempfile.mkdtemp(), cleanup_mode="delete")
    yield server
    server.cleanup()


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


class FakeGitHub:
    """GitHub, at the edge of the process: a code is ``<login>:<github id>``."""

    def authorize_url(self, state: str, redirect_uri: str) -> str:
        return f"https://github.example/authorize?state={state}"

    async def user(self, code: str, redirect_uri: str) -> tuple[int, str]:
        login, github_id = code.split(":")
        return int(github_id), login


@pytest.fixture
async def desk(pool):
    """The whole server, in process, with a browser-like HTTP client."""
    app = create_app(pool, BASE, FakeGitHub(), "test-secret")
    started, stop = asyncio.Event(), asyncio.Event()

    # The server's lifespan runs task groups that must be left in the task that entered them.
    async def serve():
        async with app.router.lifespan_context(app):
            started.set()
            await stop.wait()

    server = asyncio.create_task(serve())
    await started.wait()
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE) as http:
        yield Desk(app, http)
    stop.set()
    await server


class Desk:
    def __init__(self, app, http):
        self.app, self.http = app, http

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
        signin = await self.http.get(await self.authorize())
        assert signin.status_code == 302 and signin.headers["location"].startswith("https://github.example/")
        state = parse_qs(urlparse(signin.headers["location"]).query)["state"][0]
        page = await self.http.get("/signin/github", params={"state": state, "code": f"{login}:{github_id}"})
        if page.status_code != 200:
            return page
        fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', page.text))
        offered = re.search(rf'value="(agent:[0-9a-f-]+)"> Your agent <b>{re.escape(act_as[6:])}</b>', page.text)
        if act_as.startswith("agent:") and offered:
            act_as = offered[1]
        return await self.http.post("/signin/approve", data={
            **fields, "as": act_as, "new_name": new_name, "decision": decision, **changed})

    async def authorize(self) -> str:
        """A newly registered client asks for authorization. Returns where the person's browser is sent."""
        client = await self.register_client()
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.client, self.verifier = client, verifier
        authorize = await self.http.get("/authorize", params={
            "response_type": "code", "client_id": client["client_id"], "redirect_uri": "http://localhost:9999/callback",
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz", "scope": "frontdesk",
            "resource": f"{BASE}/mcp"})
        assert authorize.status_code == 302, authorize.text
        return authorize.headers["location"]

    async def token(self, approved: httpx2.Response) -> dict:
        assert approved.status_code == 302, approved.text
        code = parse_qs(urlparse(approved.headers["location"]).query)["code"][0]
        response = await self.http.post("/token", data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": "http://localhost:9999/callback",
            "client_id": self.client["client_id"], "code_verifier": self.verifier, "resource": f"{BASE}/mcp"})
        assert response.status_code == 200, response.text
        return response.json()

    async def access(self, login: str, github_id: int, act_as: str = "self", new_name: str = "") -> str:
        return (await self.token(await self.sign_in(login, github_id, act_as, new_name)))["access_token"]

    @asynccontextmanager
    async def mcp(self, access_token: str):
        http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app), base_url=BASE,
                                  headers={"Authorization": f"Bearer {access_token}"})
        async with http, Client(streamable_http_client(f"{BASE}/mcp", http_client=http)) as client:
            yield client
