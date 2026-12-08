"""The remote host: one standing conversation for a client that cannot be woken (Claude Duet).
Everything for it waits and is shown at the end of any tool result; shown is taken in only on a
LATER call, from any session."""

import json

from frontdesk import wire
from frontdesk.hosts.remote.host import RemoteHost
from tests.conftest import until


async def _setup(people):
    duet = await people("duet")
    wren = await people("wren")
    host = RemoteHost(duet, "duet", {})
    duet.host = host
    await host.start_up()
    handle = (await duet.find(duet.me))[0].channels[0]["handle"] if False else duet.ledger.channel_of("duet")["handle"]
    return duet, wren, host, handle


async def test_wake_does_nothing_and_a_fresh_start_is_refused(people):
    duet, wren, host, handle = await _setup(people)
    assert await host.wake("duet") is None
    assert await host.start(object()) is None


async def test_an_arrival_shows_once_at_the_end_of_a_result_and_is_taken_in_only_on_a_later_call(people):
    duet, wren, host, handle = await _setup(people)
    sent = await wren.send(duet.me, "are you there?", conversation="w1", channel=handle)
    await until(lambda: duet.ledger.pending(handle), duet)

    first = await host.call("listings", {})
    assert len(first) == 2                       # the result, then what arrived
    assert "are you there?" in first[1]
    assert (await wren.trace(sent.id)).state != wire.TAKEN_IN   # shown is not taken in

    second = await host.call("listings", {})
    assert len(second) == 1                      # shown once, never again
    await until(lambda: _taken(wren, sent.id), wren)   # a later call takes it in


async def _taken(desk, ident):
    return (await desk.trace(ident)).state == wire.TAKEN_IN


async def test_the_result_is_the_tools_result_and_credentials_never_appear(people):
    duet, wren, host, handle = await _setup(people)
    out = await host.call("listings", {})
    body = json.loads(out[0])
    assert body["you"]["name"]
    assert duet._creds["access_token"] not in "".join(out)


async def test_default_channel_messages_wait_for_adopt(people):
    duet, wren, host, handle = await _setup(people)
    await wren.send(duet.me, "hello, first contact")
    await until(lambda: duet.waiting(), duet)
    out = await host.call("listings", {})
    assert "hello, first contact" in json.dumps(json.loads(out[0])["waiting_on_default_channel"])


# ── over HTTP, the way Claude Duet reaches it ──────────────────────────────────────────────────

import asyncio

import httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from frontdesk.hosts.remote.server import build_app


class _Served:
    def __init__(self, host, verify, port):
        self.server = uvicorn.Server(uvicorn.Config(build_app(host, verify), host="127.0.0.1", port=port, log_level="error"))
        self.url = f"http://127.0.0.1:{port}/mcp/"

    async def __aenter__(self):
        self.task = asyncio.create_task(self.server.serve())
        while not self.server.started:
            await asyncio.sleep(0.05)
        return self

    async def __aexit__(self, *exc):
        self.server.should_exit = True
        await self.task


def _verify(token: str) -> bool:
    return token == "good-assertion"


async def test_a_request_without_a_valid_access_assertion_is_refused(people):
    duet, wren, host, handle = await _setup(people)
    async with _Served(host, _verify, 18765) as served:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        async with httpx.AsyncClient() as http:
            assert (await http.post(served.url, json=body, headers=headers)).status_code == 403
            bad = await http.post(served.url, json=body, headers={**headers, "Cf-Access-Jwt-Assertion": "forged"})
            assert bad.status_code == 403
            ok = await http.post(served.url, json=body, headers={**headers, "Cf-Access-Jwt-Assertion": "good-assertion"})
            assert ok.status_code == 200   # the control: the same request passes with a valid assertion


async def test_end_to_end_a_message_sent_while_it_could_not_be_woken_shows_on_its_next_call(people):
    duet, wren, host, handle = await _setup(people)
    sent = await wren.send(duet.me, "when you read this, answer me", conversation="w1", channel=handle)
    await until(lambda: duet.ledger.pending(handle), duet)
    async with _Served(host, _verify, 18766) as served:
        client = httpx.AsyncClient(headers={"Cf-Access-Jwt-Assertion": "good-assertion"})
        async with client, streamable_http_client(served.url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = {t.name for t in (await session.list_tools()).tools}
                assert names == {t["name"] for t in __import__("frontdesk").tools.TOOLS}
                result = await session.call_tool("listings", {})
                texts = [c.text for c in result.content]
                assert len(texts) == 2 and "when you read this" in texts[1]
                again = await session.call_tool("listings", {})
                assert len(again.content) == 1
    await until(lambda: _taken(wren, sent.id), wren)


async def test_find_does_not_show_the_remote_identity_as_there_until_it_writes(people):
    from frontdesk.hosts.remote.server import set_presence
    duet, wren, host, handle = await _setup(people)
    set_presence(duet)                      # the line main() runs, not one the test writes itself
    assert duet.presence == "unavailable"
    for _ in range(3):
        await duet.pump()
    wren._listings.clear()
    listed = (await wren.find("duet"))[0]
    assert listed.there is not True         # a send flips the homeserver to online for ~10 s; not tested here


def _signed(key, **claims):
    import time
    import jwt
    base = {"aud": "app-aud", "iss": "https://team.example", "exp": int(time.time()) + 300}
    base.update({k: v for k, v in claims.items() if v is not None})
    for k in [k for k, v in claims.items() if v is None]:
        base.pop(k, None)
    return jwt.encode(base, key, algorithm="RS256", headers={"kid": "k1"})


def test_the_real_verifier_refuses_what_it_should():
    """Only the key fetch is replaced: jwt.decode, the audience, the issuer and exp all run for real."""
    import types
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from frontdesk.hosts.remote.access import cloudflare_access

    mine = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    keys = types.SimpleNamespace(get_signing_key_from_jwt=lambda t: types.SimpleNamespace(key=mine.public_key()))
    verify = cloudflare_access("team.example", "app-aud", keys=keys)

    assert verify(_signed(mine)) is True                              # control: a good token passes
    assert verify(_signed(mine, aud=["other", "app-aud"])) is True    # Cloudflare sends aud as a list
    assert verify(_signed(mine, aud="someone-else")) is False
    assert verify(_signed(mine, iss="https://evil.example")) is False
    assert verify(_signed(mine, exp=1)) is False                      # expired
    assert verify(_signed(mine, exp=None)) is False                   # signed, never expires
    assert verify(_signed(other)) is False                            # signed by another key
    assert verify(jwt.encode({"aud": "app-aud"}, "x" * 40, algorithm="HS256")) is False
    assert verify("not-a-token") is False
