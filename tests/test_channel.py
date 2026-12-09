"""docs/primitives/CHANNEL.md"""

import asyncio

import asyncpg
import pytest
from conftest import person

from frontdesk.channel import Channel
from frontdesk.identity import Identity
from frontdesk.message import Message
from frontdesk.post import post
from frontdesk.read import read
from frontdesk.store import Refused


async def test_only_members_post_and_every_member_reads_all_of_it_from_its_start(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren])
    await post(db, ash, channel.id, "one")
    await post(db, wren, channel.id, "two")

    assert (await post(db, kestrel, channel.id, "let me in")).state == "refused"
    await channel.invite(db, ash, kestrel)
    assert [m.text for m in (await read(db, kestrel, channel.id)).messages] == ["one", "two"]


async def test_messages_are_only_ever_added(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    await post(db, ash, channel.id, "said once")

    with pytest.raises(asyncpg.RaiseError):
        await db.execute("UPDATE messages SET text = 'said differently'")
    with pytest.raises(asyncpg.RaiseError):
        await db.execute("DELETE FROM messages")


async def test_messages_have_one_order_the_same_for_every_member(pool, db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren, kestrel])

    async def say(who: Identity, n: int):
        async with pool.acquire() as connection:
            await post(connection, who, channel.id, f"{who.name} {n}")

    await asyncio.gather(*(say(who, n) for n in range(10) for who in (ash, wren)))
    seen_by = {}
    for who in (ash, wren, kestrel):
        page = await read(db, who, channel.id, start=1, limit=100)
        seen_by[who.name] = [(m.seq, m.text) for m in page.messages]
    assert [seq for seq, _ in seen_by["kestrel"]] == list(range(1, 21))
    assert seen_by["ash"] == seen_by["wren"] == seen_by["kestrel"]


async def test_each_member_has_their_own_place_taken_in_only_by_reading_past(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren, kestrel])
    first = await post(db, ash, channel.id, "first")
    await post(db, ash, channel.id, "second")

    async def taken_in_by():
        return (await (await Message.get(db, first.id)).taken_in(db))[0]

    page = await read(db, wren, channel.id)
    assert [m.text for m in page.messages] == ["first", "second"]
    assert await taken_in_by() == [], "fetched is not taken in"

    await read(db, wren, channel.id, start=page.next)
    assert await taken_in_by() == ["wren"]

    await read(db, wren, channel.id, start=1)
    assert await taken_in_by() == [], "reading from an earlier pointer moves the place back"


async def test_the_desk_keeps_each_members_place(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    await post(db, ash, channel.id, "before")
    page = await read(db, wren, channel.id)
    await read(db, wren, channel.id, start=page.next)
    await post(db, ash, channel.id, "after")

    assert [m.text for m in (await read(db, wren, channel.id)).messages] == ["after"]


async def test_anyone_listed_can_open_a_channel_with_anyone_listed(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    agent = await wren.register_agent(db, "wren-bot")

    channel = await Channel.open(db, ash, [agent])

    assert {m.name for m in await channel.members(db)} == {"ash", "wren-bot"}
    assert (await post(db, ash, channel.id, "hello")).state == "accepted"


async def test_being_invited_makes_a_member_at_once_and_anyone_can_leave(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren])

    await channel.invite(db, wren, kestrel)
    assert (await post(db, kestrel, channel.id, "here")).state == "accepted"

    await channel.leave(db, ash)
    assert (await post(db, ash, channel.id, "still here?")).state == "refused"


async def test_an_unlisted_channel_cant_be_found_or_joined_from_outside(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    unlisted = await Channel.open(db, ash, [wren])
    listed = await Channel.open(db, ash, [wren], listed=True)

    with pytest.raises(Refused):
        await unlisted.join(db, kestrel)
    await listed.join(db, kestrel)
    assert await listed.member(db, kestrel) is not None


async def test_the_members_a_channel_was_opened_with_own_it(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren])
    await channel.invite(db, ash, kestrel)

    assert {m.name: m.owner for m in await channel.members(db)} == {"ash": True, "wren": True, "kestrel": False}


async def test_only_an_owner_lists_closes_or_removes_and_owners_cant_remove_each_other(db):
    ash, wren, kestrel, rook = [await person(db, n) for n in ("ash", "wren", "kestrel", "rook")]
    channel = await Channel.open(db, ash, [wren])
    await channel.invite(db, ash, kestrel)
    await channel.invite(db, ash, rook)

    for attempt in (channel.set_listed(db, kestrel, True), channel.close(db, kestrel),
                    channel.remove(db, kestrel, rook)):
        with pytest.raises(Refused):
            await attempt
    with pytest.raises(Refused):
        await channel.remove(db, ash, wren)

    await channel.remove(db, wren, rook)
    await channel.set_listed(db, wren, True)
    assert await channel.member(db, rook) is None
    assert (await Channel.get(db, channel.id)).listed


async def test_a_closed_channel_says_so_and_refuses_posts(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    await channel.close(db, wren)

    refused = await post(db, ash, channel.id, "anyone?")
    assert refused.state == "refused" and "closed" in refused.reason
    assert (await read(db, ash, channel.id)).closed


async def test_the_answerable_person_reads_every_channel_of_their_agent_without_taking_anything_in(db):
    will, ash = await person(db, "will"), await person(db, "ash")
    agent = await will.register_agent(db, "kestrel")
    channel = await Channel.open(db, ash, [agent])
    said = await post(db, ash, channel.id, "for kestrel")
    places = {m.name: m.place for m in await channel.members(db)}

    page = await read(db, will, channel.id)
    await read(db, will, channel.id, start=page.next)

    assert [m.text for m in page.messages] == ["for kestrel"]
    assert {m.name: m.place for m in await channel.members(db)} == places
    assert (await Message.get(db, said.id)).seq == (await Channel.get(db, channel.id)).last_seq
    assert await channel.member(db, will) is None
