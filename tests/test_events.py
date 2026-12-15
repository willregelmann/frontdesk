"""docs/interfaces/EVENTS.md and docs/capabilities/DELIVER.md, through MCP's events extension over HTTP."""

import asyncio
import itertools
import json
from contextlib import asynccontextmanager

from frontdesk.channel import Channel
from frontdesk.identity import Identity
from frontdesk.post import post, what_became
from frontdesk.read import read

VERSION = "2026-07-28"
EVENTS = "io.modelcontextprotocol/events"
NOT_FOUND, FORBIDDEN, UNSUPPORTED, INVALID_PARAMS = -32023, -32024, -32026, -32602
_ids = itertools.count(1)


def _request(token: str, method: str, params: dict, extensions: dict | None = None) -> dict:
    headers = {"Authorization": f"Bearer {token}", "MCP-Protocol-Version": VERSION, "Mcp-Method": method,
               "Accept": "application/json, text/event-stream"}
    if "name" in params:
        headers["Mcp-Name"] = params["name"]
    meta = {"io.modelcontextprotocol/protocolVersion": VERSION,
            "io.modelcontextprotocol/clientCapabilities": {"extensions": {EVENTS: {}} if extensions is None
                                                           else extensions}}
    return {"headers": headers, "json": {"jsonrpc": "2.0", "id": next(_ids), "method": method,
                                         "params": {**params, "_meta": meta}}}


async def call(desk, token: str, method: str, params: dict, **kwargs) -> dict:
    """One request; the JSON-RPC response, whether it came as JSON or as the last frame of a stream."""
    response = await desk.http.post("/mcp", **_request(token, method, params, **kwargs))
    if response.headers["content-type"].startswith("text/event-stream"):
        return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")][-1]
    return response.json()


async def poll(desk, token: str, channel: str, cursor: str | None, **extra) -> dict:
    reply = await call(desk, token, "events/poll", {"name": "channel.message", "arguments": {"channel": channel},
                                                    "cursor": cursor, **extra})
    assert "result" in reply, reply
    return reply["result"]


@asynccontextmanager
async def stream(desk, token: str, channel: str, cursor: str | None = None, **extra):
    """An open events/stream. Yields a function returning the next frame, failing if none comes in time."""
    request = _request(token, "events/stream", {"name": "channel.message", "arguments": {"channel": channel},
                                                "cursor": cursor, **extra})
    async with desk.http.stream("POST", "/mcp", timeout=None, **request) as response:
        assert response.status_code == 200
        lines = response.aiter_lines()

        async def next_frame(within: float = 5) -> dict:
            while True:
                line = await asyncio.wait_for(anext(lines), within)
                if line.startswith("data:"):
                    return json.loads(line[5:])

        yield next_frame


async def next_event(next_frame, within: float = 5) -> dict:
    while (frame := await next_frame(within))["method"] != "notifications/events/event":
        pass
    return frame["params"]


async def next_change(next_frame) -> dict:
    """The next frame that isn't a heartbeat."""
    while (frame := await next_frame())["method"] == "notifications/events/heartbeat":
        pass
    return frame


async def setup(desk, db, *others: str):
    """Ash, signed in through a client, in a channel with the identities named."""
    token = await desk.access("ash", 1)
    ash = await Identity.named(db, "ash")
    members = [await Identity.named(db, name) or await Identity.sign_in(db, 100 + n, name)
               for n, name in enumerate(others)]
    return token, ash, members, await Channel.open(db, ash, members)


async def test_an_events_cursor_is_the_pointer_read_uses(desk, db):
    token, ash, [wren], channel = await setup(desk, db, "wren")
    for n in range(3):
        await post(db, wren, channel.id, f"m{n + 1}")

    first = await poll(desk, token, channel.id, "1", maxEvents=2)
    assert [e["data"]["text"] for e in first["events"]] == ["m1", "m2"] and first["hasMore"]
    page = await read(db, ash, channel.id, start=int(first["cursor"]))
    assert [m.text for m in page.messages] == ["m3"]

    await post(db, wren, channel.id, "m4")
    after_read = await poll(desk, token, channel.id, str(page.next))
    assert [e["data"]["text"] for e in after_read["events"]] == ["m4"]


async def test_subscribing_to_a_channel_follows_the_same_rule_as_reading_it(desk, db):
    _token, ash, [_wren], channel = await setup(desk, db, "wren")
    outsider = await desk.access("kestrel", 3)
    will = await desk.access("will", 4)
    agent = await (await Identity.named(db, "will")).register_agent(db, "rook")
    watched = await Channel.open(db, ash, [agent])
    await post(db, ash, watched.id, "for rook")

    not_member = await call(desk, outsider, "events/poll", {"name": "channel.message",
                                                            "arguments": {"channel": channel.id}, "cursor": "1"})
    no_channel = await call(desk, outsider, "events/poll", {"name": "channel.message",
                                                            "arguments": {"channel": "ch_nowhere"}, "cursor": "1"})
    assert not_member["error"]["code"] == no_channel["error"]["code"] == NOT_FOUND
    assert [e["data"]["text"] for e in (await poll(desk, will, watched.id, "1"))["events"]] == ["for rook"]


async def test_subscribing_to_a_listed_channel_from_outside_is_forbidden_not_unknown(desk, db):
    _token, ash, _others, channel = await setup(desk, db, "wren")
    await Channel.set_listed(db, ash, channel.id, True)

    outside = await call(desk, await desk.access("kestrel", 3), "events/poll", {
        "name": "channel.message", "arguments": {"channel": channel.id}, "cursor": "1"})

    assert outside["error"]["code"] == FORBIDDEN and "join" in outside["error"]["message"]


async def test_an_event_never_counts_as_taken_in(desk, db):
    token, ash, [wren], channel = await setup(desk, db, "wren")
    said = await post(db, wren, channel.id, "hello")
    await post(db, wren, channel.id, "again")

    polled = await poll(desk, token, channel.id, "1")
    await poll(desk, token, channel.id, polled["cursor"])
    async with stream(desk, token, channel.id, "1") as next_frame:
        await next_event(next_frame)
        await next_event(next_frame)
        await post(db, wren, channel.id, "and again")
        await next_event(next_frame)

    assert (await what_became(db, wren, said.attempt)).not_yet == ["ash"]
    assert (await read(db, ash, channel.id)).start == 1


async def test_a_subscriber_that_resumes_from_its_last_pointer_misses_nothing(desk, db):
    token, _ash, [wren], channel = await setup(desk, db, "wren")
    await post(db, wren, channel.id, "one")
    async with stream(desk, token, channel.id, "1") as next_frame:
        first = await next_event(next_frame)
    await post(db, wren, channel.id, "two")
    await post(db, wren, channel.id, "three")

    async with stream(desk, token, channel.id, first["cursor"]) as next_frame:
        rest = [await next_event(next_frame), await next_event(next_frame)]

    assert [first["data"]["text"], *(e["data"]["text"] for e in rest)] == ["one", "two", "three"]
    assert rest[-1]["cursor"] == "4"


async def test_when_delivery_skipped_messages_the_subscriber_is_told(desk, db):
    token, _ash, [wren], channel = await setup(desk, db, "wren")
    await post(db, wren, channel.id, "old")
    await asyncio.sleep(0.5)
    await post(db, wren, channel.id, "new")

    skipped = await poll(desk, token, channel.id, "1", maxAgeMs=250)
    async with stream(desk, token, channel.id, "1", maxAgeMs=250) as next_frame:
        active = await next_frame()

    assert skipped["truncated"] and [e["data"]["text"] for e in skipped["events"]] == ["new"]
    assert active["method"] == "notifications/events/active" and active["params"]["truncated"]
    assert not (await poll(desk, token, channel.id, "1"))["truncated"]


async def test_a_message_is_delivered_only_to_subscriptions_following_its_channel(desk, db):
    token, ash, [wren], followed = await setup(desk, db, "wren")
    other = await Channel.open(db, ash, [wren])

    async with stream(desk, token, followed.id) as next_frame:
        await next_frame()
        await post(db, wren, other.id, "elsewhere")
        await post(db, wren, followed.id, "here")
        event = await next_event(next_frame)

    assert event["data"]["text"] == "here"


async def test_a_waking_message_is_delivered_as_soon_as_it_can_be(desk, db):
    token, _ash, [wren], channel = await setup(desk, db, "wren")

    async with stream(desk, token, channel.id, heartbeatMs=60_000) as next_frame:
        active = await next_frame()
        await post(db, wren, channel.id, "now")
        event = await next_event(next_frame, within=2)

    assert active["params"]["cursor"] == "1"
    assert (event["data"]["text"], event["cursor"]) == ("now", "2")


async def test_a_stream_ends_at_once_when_its_subscriber_can_no_longer_read_the_channel(desk, db):
    token, ash, _others, channel = await setup(desk, db, "wren")

    async with stream(desk, token, channel.id) as next_frame:
        await next_frame()
        await Channel.leave(db, ash, channel.id)
        ended = await next_change(next_frame)

    assert ended["method"] == "notifications/events/terminated"
    assert ended["params"]["error"]["code"] == NOT_FOUND


async def test_a_stream_ends_at_once_when_its_approval_is_withdrawn(desk, db):
    token, _ash, _others, channel = await setup(desk, db, "wren")

    async with stream(desk, token, channel.id) as next_frame:
        await next_frame()
        await desk.http.post("/revoke", data={"token": token, "client_id": desk.client["client_id"],
                                              "client_secret": ""})
        ended = await next_change(next_frame)

    assert ended["method"] == "notifications/events/terminated"
    assert ended["params"]["error"]["code"] == FORBIDDEN


async def test_the_events_extension_lists_its_event_and_needs_the_client_to_opt_in(desk, db):
    token = await desk.access("ash", 1)

    listed = await call(desk, token, "events/list", {})
    without = await call(desk, token, "events/list", {}, extensions={})

    assert [e["name"] for e in listed["result"]["events"]] == ["channel.message"]
    assert without["error"]["code"] == -32021


async def test_a_subscriber_to_a_closed_channel_is_given_what_is_left_and_then_told_it_is_closed(desk, db):
    token, _ash, [wren], channel = await setup(desk, db, "wren")
    await post(db, wren, channel.id, "last words")
    await Channel.close(db, wren, channel.id)

    async with stream(desk, token, channel.id, "1") as next_frame:
        left, ended = await next_event(next_frame), await next_change(next_frame)
    last = await poll(desk, token, channel.id, "1")
    after = await call(desk, token, "events/poll", {"name": "channel.message", "arguments": {"channel": channel.id},
                                                    "cursor": last["cursor"]})

    assert left["data"]["text"] == last["events"][0]["data"]["text"] == "last words"
    assert ended["method"] == "notifications/events/terminated"
    assert ended["params"]["error"]["code"] == after["error"]["code"] == UNSUPPORTED


async def test_a_stream_ends_at_once_when_its_channel_is_closed(desk, db):
    token, _ash, [wren], channel = await setup(desk, db, "wren")

    async with stream(desk, token, channel.id) as next_frame:
        await next_frame()
        await Channel.close(db, wren, channel.id)
        ended = await next_change(next_frame)

    assert ended["method"] == "notifications/events/terminated"


async def test_a_waking_message_is_delivered_promptly_after_the_database_connection_was_lost(desk, db):
    token, _ash, [wren], channel = await setup(desk, db, "wren")

    async with stream(desk, token, channel.id, heartbeatMs=60_000) as next_frame:
        await next_frame()
        [lost] = await db.fetch("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                                "WHERE datname = current_database() AND query LIKE 'LISTEN%'")
        await post(db, wren, channel.id, "still there?")
        event = await next_event(next_frame)

    assert lost[0] and event["data"]["text"] == "still there?"


async def test_an_event_carries_the_message_as_read_returns_it(desk, db):
    token, _ash, [wren], channel = await setup(desk, db, "wren")
    await post(db, wren, channel.id, "hello", for_members=["ash"])

    [event] = (await poll(desk, token, channel.id, "1"))["events"]
    async with desk.mcp(token) as client:
        read_back = json.loads((await client.call_tool("read", {"channel": channel.id})).content[0].text)

    assert [event["data"]] == read_back["messages"]
    assert (event["data"]["channel"], event["data"]["from"]) == (channel.id, "wren")


async def test_a_cursor_that_isnt_one_is_the_callers_mistake(desk, db):
    token, _ash, _others, channel = await setup(desk, db, "wren")

    for cursor in ("\u00b2", "-1", "9" * 5000):
        reply = await call(desk, token, "events/poll", {
            "name": "channel.message", "arguments": {"channel": channel.id}, "cursor": cursor})
        assert reply["error"]["code"] == INVALID_PARAMS
