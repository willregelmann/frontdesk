"""docs/interfaces/TOOLS.md, through the real MCP transport with tokens from sign-in."""

import json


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
        became = body(await client.call_tool("what_became", {"id": posted["id"]}))
        page = body(await client.call_tool("read", {"channel": channel, "start": 2}))

    assert became["taken_in_by"] == [] and became["not_yet"] == ["wren"]
    assert [(m["from"], m["text"], m["answers"]) for m in page["messages"]] == [("wren", "green", 1)]


async def test_the_tools_are_the_same_on_every_client_and_never_take_the_sender_or_a_proof(desk):
    async with desk.mcp(await desk.access("ash", 1)) as first, desk.mcp(await desk.access("wren", 2)) as second:
        tools = (await first.list_tools()).tools
        assert [t.model_dump() for t in tools] == [t.model_dump() for t in (await second.list_tools()).tools]

    parameters = {name for tool in tools for name in tool.input_schema.get("properties", {})}
    assert not parameters & {"from", "sender", "as", "identity", "token", "secret", "password"}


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
