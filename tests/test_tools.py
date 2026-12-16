"""docs/interfaces/TOOLS.md, through the real MCP transport with tokens from sign-in."""

import json
import re


def body(result) -> dict:
    return json.loads(result.content[0].text)


async def test_everything_works_through_the_tools_and_sign_in_alone(desk):
    ash, wren = await desk.access("ash", 1), await desk.access("wren", 2)

    async with desk.mcp(ash) as client:
        channel = body(await client.call_tool("open", {"members": ["wren"], "description": "a question"}))["channel"]
        posted = body(await client.call_tool("post", {"channel": channel, "text": "can you check the build?"}))
    async with desk.mcp(wren) as client:
        [mine] = body(await client.call_tool("find", {}))["your_channels"]
        assert (mine["id"], mine["unread"]) == (channel, 1)
        page = body(await client.call_tool("read", {"channel": channel}))
        await client.call_tool("post", {"channel": channel, "text": "green", "answers": page["messages"][0]["n"]})
    async with desk.mcp(ash) as client:
        became = body(await client.call_tool("what_became", {"attempt": posted["attempt"]}))
        page = body(await client.call_tool("read", {"channel": channel, "start": 2}))

    assert became["taken_in_by"] == [] and became["not_yet"] == ["wren"]
    assert [(m["from"], m["text"], m["answers"]) for m in page["messages"]] == [("wren", "green", 1)]


async def test_the_tools_are_the_same_on_every_client_and_never_take_the_sender_or_a_proof(desk):
    async with desk.mcp(await desk.access("ash", 1)) as first, desk.mcp(await desk.access("wren", 2)) as second:
        tools = (await first.list_tools()).tools
        assert [t.model_dump() for t in tools] == [t.model_dump() for t in (await second.list_tools()).tools]

    parameters = {name for tool in tools for name in tool.input_schema.get("properties", {})}
    assert not parameters & {"from", "sender", "as", "identity", "token", "secret", "password"}


async def test_what_is_waiting_says_who_sent_it_how_it_arrives_whom_it_is_for_and_what_it_answers(desk):
    ash, wren = await desk.access("ash", 1), await desk.access("wren", 2)

    async with desk.mcp(ash) as client:
        channel = body(await client.call_tool("open", {"members": ["wren"]}))["channel"]
        await client.call_tool("post", {"channel": channel, "text": "when you can", "arrive": "wait",
                                        "for_members": ["wren"], "session": "ash's second window"})
        await client.call_tool("post", {"channel": channel, "text": "or sooner", "answers": 1})
    async with desk.mcp(wren) as client:
        found = body(await client.call_tool("waiting", {"session": "s1", "places": {channel: 1}}))
        [message, _] = body(await client.call_tool("read", {"channel": channel}))["messages"]

    [answer, waits] = found["messages"]
    assert (waits["channel"], waits["n"], waits["from"], waits["from_kind"]) == (channel, 1, "ash", "person")
    assert (waits["arrive"], waits["for"], waits["session"]) == ("wait", [found["you"]], "ash's second window")
    assert (answer["answers"], waits["answers"]) == (1, None)
    assert "text" not in waits and waits == {field: message[field] for field in waits}


async def test_a_tool_that_failed_says_it_failed(desk):
    async with desk.mcp(await desk.access("ash", 1)) as client:
        refused = await client.call_tool("post", {"channel": "ch_nowhere", "text": "hello?"})
        unread = await client.call_tool("read", {"channel": "ch_nowhere"})

    assert refused.is_error and unread.is_error


async def test_the_agent_is_told_at_session_start_that_answers_arrive_only_in_its_channels(desk):
    async with desk.mcp(await desk.access("ash", 1)) as client:
        assert client.instructions and "read" in client.instructions


async def test_nothing_is_reached_without_sign_in(desk):
    response = await desk.http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert response.status_code == 401
    assert "resource_metadata" in response.headers.get("www-authenticate", "")


async def test_an_outsider_is_told_the_same_of_an_unlisted_channel_as_of_one_that_doesnt_exist(desk):
    async with desk.mcp(await desk.access("wren", 2)) as client:
        unlisted = body(await client.call_tool("open", {"members": []}))["channel"]

    async with desk.mcp(await desk.access("ash", 1)) as client:
        async def told(tool: str, channel: str, arguments: dict) -> str:
            result = await client.call_tool(tool, {"channel": channel, **arguments})
            assert result.is_error
            return re.sub(r"[0-9a-f-]{36}", "<attempt>", result.content[0].text.replace(channel, "<channel>"))

        values = {"text": "hello?", "name": "ash", "listed": True}
        for tool in (await client.list_tools()).tools:
            required = tool.input_schema.get("required", [])
            if "channel" in required:
                arguments = {name: values[name] for name in required if name != "channel"}
                assert await told(tool.name, unlisted, arguments) == await told(tool.name, "ch_nowhere", arguments)


async def test_an_outsider_to_a_listed_channel_is_told_to_join_it(desk):
    async with desk.mcp(await desk.access("wren", 2)) as client:
        listed = body(await client.call_tool("open", {"members": [], "listed": True}))["channel"]

    async with desk.mcp(await desk.access("ash", 1)) as client:
        for tool, arguments in (("read", {}), ("post", {"text": "hello?"}), ("invite", {"name": "ash"})):
            told = await client.call_tool(tool, {"channel": listed, **arguments})
            assert told.is_error and "join it" in told.content[0].text
        assert not (await client.call_tool("join", {"channel": listed})).is_error
        assert not (await client.call_tool("post", {"channel": listed, "text": "hello"})).is_error


async def test_a_read_from_something_that_isnt_a_time_says_so(desk):
    async with desk.mcp(await desk.access("ash", 1)) as client:
        channel = body(await client.call_tool("open", {"members": []}))["channel"]
        result = await client.call_tool("read", {"channel": channel, "since": "yesterday"})

    assert result.is_error and "since" in result.content[0].text
