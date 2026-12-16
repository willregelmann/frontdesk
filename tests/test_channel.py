"""docs/primitives/CHANNEL.md"""

import asyncio

import asyncpg
import pytest
from conftest import person

from frontdesk.channel import Channel
from frontdesk.find import find
from frontdesk.identity import Identity
from frontdesk.post import post, what_became
from frontdesk.read import read
from frontdesk.store import Refused


async def test_only_members_post_and_every_member_reads_all_of_it_from_its_start(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren])
    await post(db, ash, channel.id, "one")
    await post(db, wren, channel.id, "two")

    assert (await post(db, kestrel, channel.id, "let me in")).state == "refused"
    await Channel.invite(db, ash, channel.id, kestrel)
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
        return (await what_became(db, ash, first.attempt)).taken_in_by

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

    assert (await find(db, ash)).your_channels[0].members == ["ash", "wren/wren-bot"]
    assert (await post(db, ash, channel.id, "hello")).state == "accepted"


async def test_being_invited_makes_a_member_at_once_and_anyone_can_leave(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren])

    await Channel.invite(db, wren, channel.id, kestrel)
    assert (await post(db, kestrel, channel.id, "here")).state == "accepted"

    await Channel.leave(db, ash, channel.id)
    assert (await post(db, ash, channel.id, "still here?")).state == "refused"


async def test_an_unlisted_channel_cant_be_found_or_joined_from_outside(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    unlisted = await Channel.open(db, ash, [wren])
    listed = await Channel.open(db, ash, [wren], listed=True)

    with pytest.raises(Refused):
        await Channel.join(db, kestrel, unlisted.id)
    await Channel.join(db, kestrel, listed.id)
    assert (await post(db, kestrel, listed.id, "hello")).state == "accepted"


async def test_the_members_a_channel_was_opened_with_own_it(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren])
    await Channel.invite(db, ash, channel.id, kestrel)

    [shown] = (await find(db, ash)).your_channels
    assert (shown.owners, shown.members) == (["ash", "wren"], ["ash", "kestrel", "wren"])


async def test_only_an_owner_lists_closes_or_removes_and_owners_cant_remove_each_other(db):
    ash, wren, kestrel, rook = [await person(db, n) for n in ("ash", "wren", "kestrel", "rook")]
    channel = await Channel.open(db, ash, [wren])
    await Channel.invite(db, ash, channel.id, kestrel)
    await Channel.invite(db, ash, channel.id, rook)

    for attempt in (Channel.set_listed(db, kestrel, channel.id, True), Channel.close(db, kestrel, channel.id),
                    Channel.remove(db, kestrel, channel.id, rook)):
        with pytest.raises(Refused):
            await attempt
    with pytest.raises(Refused):
        await Channel.remove(db, ash, channel.id, wren)

    await Channel.remove(db, wren, channel.id, rook)
    await Channel.set_listed(db, wren, channel.id, True)
    [shown] = (await find(db, rook)).listed_channels
    assert shown.members == ["ash", "kestrel", "wren"]


async def test_a_closed_channel_says_so_and_refuses_posts(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    await Channel.close(db, wren, channel.id)

    refused = await post(db, ash, channel.id, "anyone?")
    assert refused.state == "refused" and "closed" in refused.reason
    assert (await read(db, ash, channel.id)).closed


async def test_the_answerable_person_reads_every_channel_of_their_agent_without_taking_anything_in(db):
    will, ash = await person(db, "will"), await person(db, "ash")
    agent = await will.register_agent(db, "kestrel")
    channel = await Channel.open(db, ash, [agent])
    said = await post(db, ash, channel.id, "for kestrel")

    page = await read(db, will, channel.id)
    await read(db, will, channel.id, start=page.next)

    assert [m.text for m in page.messages] == ["for kestrel"]
    assert (await what_became(db, ash, said.attempt)).not_yet == ["will/kestrel"]
    assert [m.text for m in (await read(db, agent, channel.id)).messages] == ["for kestrel"]


async def test_when_the_last_owner_leaves_the_longest_standing_member_owns_the_channel(db):
    ash, wren, kestrel, rook = [await person(db, n) for n in ("ash", "wren", "kestrel", "rook")]
    channel = await Channel.open(db, ash, [wren])
    await Channel.invite(db, ash, channel.id, rook)
    await Channel.invite(db, ash, channel.id, kestrel)

    await Channel.leave(db, ash, channel.id)
    assert (await find(db, rook)).your_channels[0].owners == ["wren"]
    await Channel.leave(db, wren, channel.id)

    assert (await find(db, rook)).your_channels[0].owners == ["rook"]
    await Channel.close(db, rook, channel.id)


async def test_owners_leaving_at_the_same_moment_never_leave_a_channel_without_one(pool, db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")

    async def leave(who: Identity, id: str):
        async with pool.acquire() as connection:
            await Channel.leave(connection, who, id)

    for _ in range(20):
        channel = await Channel.open(db, ash, [wren])
        await Channel.invite(db, ash, channel.id, kestrel)
        await asyncio.gather(leave(ash, channel.id), leave(wren, channel.id))

    assert {tuple(c.owners) for c in (await find(db, kestrel)).your_channels} == {("kestrel",)}


async def test_a_channel_whose_last_member_has_left_is_closed(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [], listed=True)
    await Channel.leave(db, ash, channel.id)

    with pytest.raises(Refused):
        await Channel.join(db, wren, channel.id)
    assert (await find(db, wren)).listed_channels == []


async def test_someone_who_comes_back_keeps_their_place_and_is_not_an_owner(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    await post(db, ash, channel.id, "before")
    await read(db, wren, channel.id, start=2)
    await Channel.leave(db, wren, channel.id)
    await post(db, ash, channel.id, "while away")
    await Channel.invite(db, ash, channel.id, wren)

    assert [m.text for m in (await read(db, wren, channel.id)).messages] == ["while away"]
    assert (await find(db, wren)).your_channels[0].owners == ["ash"]


async def test_a_channel_isnt_opened_with_a_description_the_desk_cant_keep(db):
    ash = await person(db, "ash")

    for description in ("a \x00 in it", "half a \ud83d character"):
        with pytest.raises(Refused):
            await Channel.open(db, ash, [], description)

    assert (await find(db, ash)).your_channels == []
