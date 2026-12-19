"""docs/capabilities/HOLD.md"""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from conftest import FakeGitHub, person, running

from frontdesk.channel import Channel
from frontdesk.find import waiting
from frontdesk.hold import appear, held, hold, take_back
from frontdesk.post import post, what_became
from frontdesk.read import read
from frontdesk.store import Refused


def at(**ahead: float) -> datetime:
    return datetime.now(UTC) + timedelta(**ahead)


async def due(db) -> None:
    """The time of everything held comes."""
    await db.execute("UPDATE held SET until = now() - interval '5 minutes'")
    while await appear(db):
        pass


async def texts(db, who, channel) -> list[str]:
    return [m.text for m in (await read(db, who, channel.id, start=1, keep_place=True)).messages]


async def test_a_held_message_never_appears_early_and_only_its_sender_is_told_of_it(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])

    posted = await hold(db, ash, channel.id, "good morning", at(hours=1))

    assert (posted.state, posted.seq) == ("held", None)
    assert not await appear(db) and await texts(db, wren, channel) == []
    assert [h.text for h in await held(db, ash)] == ["good morning"] and await held(db, wren) == []


async def test_a_held_message_appears_at_its_time_whatever_restarted_in_between(pool, db):
    ash = await person(db, "ash")
    channel = await Channel.open(db, ash, [])
    async with running(pool, FakeGitHub()):
        await hold(db, ash, channel.id, "from before", at(seconds=2))
    assert await texts(db, ash, channel) == []

    async def appears(words: str) -> None:
        async with asyncio.timeout(15):
            while words not in await texts(db, ash, channel):
                await asyncio.sleep(0.1)

    async with running(pool, FakeGitHub()):
        await appears("from before")
        await asyncio.sleep(0.5)    # now it waits for nothing in particular
        await hold(db, ash, channel.id, "held meanwhile", at(seconds=0.5))
        await appears("held meanwhile")

    messages = (await read(db, ash, channel.id, start=1)).messages
    assert all(m.posted_at >= m.held_until for m in messages)


async def test_a_held_message_comes_to_its_sender_as_well_and_nothing_else_they_post_does(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    await post(db, ash, channel.id, "now", session="one")
    await hold(db, ash, channel.id, "later", at(hours=1), session="one")
    await due(db)

    assert [m.seq for m in (await waiting(db, ash, session="one")).messages] == [2]
    assert [m.seq for m in (await waiting(db, ash)).messages] == [2]
    assert [m.seq for m in (await waiting(db, wren)).messages] == [2, 1]


async def test_a_held_message_that_appears_late_shows_how_late(db):
    ash = await person(db, "ash")
    channel = await Channel.open(db, ash, [])
    await hold(db, ash, channel.id, "wake up", at(hours=1))
    await due(db)

    [message] = (await read(db, ash, channel.id)).messages
    assert message.posted_at - message.held_until >= timedelta(minutes=5)


async def test_a_held_message_can_be_taken_back_until_it_appears(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    # Any string can name an attempt, and what is listed has to be enough to take it back.
    await hold(db, ash, channel.id, "never mind", at(hours=1), attempt="odd \x00 \ud800 name")
    [listed] = await held(db, ash)

    with pytest.raises(Refused, match="no attempt"):
        await take_back(db, wren, listed.attempt)
    await take_back(db, ash, listed.attempt)
    kept = await hold(db, ash, channel.id, "kept", at(hours=1))
    await due(db)

    assert await texts(db, ash, channel) == ["kept"]
    assert (await what_became(db, ash, listed.attempt)).state == "taken back"
    with pytest.raises(Refused, match="accepted"):
        await take_back(db, ash, kept.attempt)


async def test_what_would_refuse_a_post_refuses_a_held_one_at_once(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren])

    refused = [await hold(db, kestrel, channel.id, "not a member", at(hours=1)),
               await hold(db, ash, channel.id, "  ", at(hours=1)),
               await hold(db, ash, channel.id, "for a stranger", at(hours=1), for_members=["kestrel"]),
               await hold(db, ash, channel.id, "answers nothing", at(hours=1), answers=3)]

    assert [r.state for r in refused] == ["refused"] * 4 and all(r.reason for r in refused)
    assert await db.fetchval("SELECT count(*) FROM held") == 0


async def test_a_held_message_whose_channel_closed_or_sender_left_is_refused_at_its_time_and_the_record_says_why(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    closing, leaving, open = [await Channel.open(db, ash, [wren]) for _ in range(3)]
    to_closed, to_left = [await hold(db, wren, c.id, "hello", at(hours=1)) for c in (closing, leaving)]
    await hold(db, wren, open.id, "still comes", at(hours=2))
    await Channel.close(db, ash, closing.id)
    await Channel.leave(db, wren, leaving.id)
    await due(db)

    assert "closed" in (await what_became(db, wren, to_closed.attempt)).reason
    assert (await what_became(db, wren, to_left.attempt)).state == "refused"
    assert await texts(db, ash, leaving) == [] and await texts(db, ash, open) == ["still comes"]


async def test_a_held_message_whose_sender_has_left_the_desk_is_refused_and_holds_up_no_other(db):
    will, wren = await person(db, "will"), await person(db, "wren")
    ash = await will.register_agent(db, "ash")
    channel = await Channel.open(db, will, [ash, wren])
    gone = await hold(db, ash, channel.id, "too late", at(hours=1))
    await hold(db, wren, channel.id, "still comes", at(hours=2))
    await Channel.leave_all(db, ash)
    await will.unlist_agent(db, ash)
    await due(db)

    assert "left" in (await what_became(db, ash, gone.attempt)).reason
    assert await texts(db, will, channel) == ["still comes"]


async def test_holding_again_under_one_name_holds_one_message(db):
    ash = await person(db, "ash")
    channel = await Channel.open(db, ash, [])
    for _ in range(2):
        assert (await hold(db, ash, channel.id, "once", at(hours=1), attempt="alarm")).state == "held"
    await due(db)
    assert (await hold(db, ash, channel.id, "once", at(hours=1), attempt="alarm")).state == "accepted"
    assert await texts(db, ash, channel) == ["once"]


async def test_the_tools_hold_list_and_take_back_and_want_an_offset_from_utc(desk):
    async with desk.mcp(await desk.access("ash", 1)) as client:
        async def call(tool, **arguments):
            result = await client.call_tool(tool, arguments)
            return "refused" if result.is_error else json.loads(result.content[0].text)
        channel = (await call("open", members=[]))["channel"]

        assert (await call("post", channel=channel, text="x", hold_until="2099-01-01T09:00:00")) == "refused"
        posted = (await call("post", channel=channel, text="x", hold_until="2099-01-01T09:00:00-05:00"))
        [listed] = (await call("held"))["held"]
        assert (posted["state"], listed["attempt"], listed["until"]) == (
            "held", posted["attempt"], "2099-01-01T14:00:00+00:00")
        assert await call("take_back", attempt=listed["attempt"]) == {"taken_back": posted["attempt"]}
        assert await call("held") == {"held": []}
