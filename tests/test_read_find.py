"""docs/capabilities/READ.md and docs/capabilities/FIND.md"""

from datetime import UTC, datetime

import pytest
from conftest import person

from frontdesk.channel import Channel
from frontdesk.find import find
from frontdesk.identity import Identity
from frontdesk.post import post
from frontdesk.read import read
from frontdesk.store import Refused


async def test_reading_from_the_pointer_last_returned_never_skips_a_message(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    seen, pointer = [], None
    for batch in range(4):
        for n in range(3):
            await post(db, ash, channel.id, f"{batch}.{n}")
        while True:
            page = await read(db, wren, channel.id, start=pointer, limit=2)
            seen += [m.text for m in page.messages]
            pointer = page.next
            if not page.more:
                break

    assert seen == [f"{b}.{n}" for b in range(4) for n in range(3)]


async def test_only_a_member_or_the_answerable_person_reads_a_channel(db):
    ash, wren, will = await person(db, "ash"), await person(db, "wren"), await person(db, "will")
    kestrel = await will.register_agent(db, "kestrel")
    channel = await Channel.open(db, ash, [kestrel])

    with pytest.raises(Refused):
        await read(db, wren, channel.id)
    await read(db, will, channel.id)


async def test_a_read_from_a_time_starts_at_the_first_message_at_or_after_it(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    await post(db, ash, channel.id, "earlier")
    since = datetime.now(UTC)
    await post(db, ash, channel.id, "later")

    page = await read(db, wren, channel.id, since=since)
    assert [m.text for m in page.messages] == ["later"] and page.next == 3

    page = await read(db, wren, channel.id, since=datetime.now(UTC))
    assert page.messages == [] and page.next == 3


async def test_a_read_returns_a_limited_number_and_says_when_there_are_more(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    for n in range(3):
        await post(db, ash, channel.id, str(n))

    page = await read(db, wren, channel.id, limit=2)
    assert (len(page.messages), page.more) == (2, True)
    page = await read(db, wren, channel.id, start=page.next, limit=2)
    assert (len(page.messages), page.more) == (1, False)


async def test_a_read_that_couldnt_reach_the_channel_says_so(db):
    ash = await person(db, "ash")
    with pytest.raises(Refused):
        await read(db, ash, "ch_nowhere")


async def test_a_pointer_past_the_end_never_takes_in_what_isnt_posted_yet(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    await read(db, wren, channel.id, start=1000)
    await post(db, ash, channel.id, "new")

    assert [m.text for m in (await read(db, wren, channel.id)).messages] == ["new"]


async def test_what_find_shows_can_be_used_as_it_is(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    await Channel.open(db, ash, [wren], description="release 4.2", listed=True)

    found = await find(db, kestrel)
    [listed] = found.listed_channels
    await Channel.join(db, kestrel, listed.id)
    [someone] = [i for i in found.identities if i.name == "ash"]
    opened = await Channel.open(db, kestrel, [await Identity.named(db, someone.name)])
    assert opened.id


async def test_your_channels_come_with_description_members_and_how_much_you_havent_taken_in(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren], description="just us")
    await post(db, ash, channel.id, "one")
    await post(db, ash, channel.id, "two")
    await post(db, wren, channel.id, "mine")

    [mine] = (await find(db, wren)).your_channels
    assert (mine.id, mine.description, mine.members, mine.unread) == (channel.id, "just us", ["ash", "wren"], 2)


async def test_an_unlisted_channel_is_shown_only_to_members_and_the_answerable_person(db):
    ash, wren, will = await person(db, "ash"), await person(db, "wren"), await person(db, "will")
    kestrel, rook = await will.register_agent(db, "kestrel"), await will.register_agent(db, "rook")
    channel = await Channel.open(db, ash, [rook, kestrel])

    def ids(found):
        return [c.id for c in found.your_channels + found.listed_channels]

    assert ids(await find(db, wren)) == []
    assert ids(await find(db, will)) == [channel.id]
    assert (await find(db, will)).your_channels[0].reading_for == ["will/kestrel", "will/rook"]


async def test_a_listed_channel_is_shown_with_its_description_owners_and_members(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren], description="open to all", listed=True)
    await Channel.join(db, kestrel, channel.id)

    [shown] = (await find(db, kestrel)).listed_channels
    assert (shown.description, shown.owners, shown.members) == ("open to all", ["ash", "wren"],
                                                                ["ash", "kestrel", "wren"])


async def test_agents_and_people_are_found_the_same_way_and_presence_is_never_claimed(db):
    will = await person(db, "will")
    await will.register_agent(db, "kestrel")

    found = {i.name: i for i in (await find(db, will)).identities}
    assert (found["will/kestrel"].kind, found["will/kestrel"].answerable) == ("agent", "will")
    assert found["will"].kind == "person"
    assert {i.there for i in found.values()} == {None}


async def test_looking_up_a_name_nobody_could_have_finds_nobody(db):
    ash = await person(db, "ash")

    for name in ("a\x00b", "half a \ud83d"):
        assert (await find(db, ash, name)).identities == []
