"""docs/capabilities/READ.md and docs/capabilities/FIND.md"""

from datetime import UTC, datetime

import pytest
from conftest import person

from frontdesk.channel import Channel
from frontdesk.find import find, waiting
from frontdesk.identity import Identity
from frontdesk.post import post, what_became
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


async def test_what_is_waiting_is_every_message_not_taken_in_across_the_finders_own_channels(db):
    ash, wren, will = await person(db, "ash"), await person(db, "wren"), await person(db, "will")
    rook = await will.register_agent(db, "rook")
    one, two, left = [await Channel.open(db, ash, [wren]) for _ in range(3)]
    for channel in (one, two, left, await Channel.open(db, ash, [], listed=True), await Channel.open(db, ash, [rook])):
        await post(db, ash, channel.id, "read by then")
        await post(db, ash, channel.id, "not yet")
    await read(db, wren, one.id, start=2)
    await Channel.leave(db, wren, left.id)

    assert {(m.channel, m.seq) for m in (await waiting(db, wren)).messages} == {(one.id, 2), (two.id, 1), (two.id, 2)}
    assert (await waiting(db, will)).messages == []


async def test_asking_what_is_waiting_moves_nobodys_place(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    said = await post(db, ash, channel.id, "hello")

    first = await waiting(db, wren, places={channel.id: 2})
    again = await waiting(db, wren)

    assert (len(first.messages), len(again.messages)) == (0, 1)
    assert (await what_became(db, ash, said.attempt)).not_yet == ["wren"]


async def test_what_is_waiting_comes_newest_first_and_says_when_some_were_left_out(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    busy, quiet = await Channel.open(db, ash, [wren]), await Channel.open(db, ash, [wren])
    for n in range(3):
        await post(db, ash, busy.id, str(n))
    await post(db, ash, quiet.id, "last")

    some, every = await waiting(db, wren, limit=2), await waiting(db, wren, limit=4)

    assert ([(m.channel, m.seq) for m in some.messages], some.more) == ([(quiet.id, 1), (busy.id, 3)], True)
    assert (len(every.messages), every.more) == (4, False)


async def test_what_one_session_posts_is_waiting_for_another_of_the_same_identity_and_not_for_itself(db):
    ash = await person(db, "ash")
    channel = await Channel.open(db, ash, [])
    await post(db, ash, channel.id, "from one", session="one")
    await post(db, ash, channel.id, "from two", session="two")
    await post(db, ash, channel.id, "from who knows")

    async def waits_for(session):
        [mine] = (await find(db, ash, session=session)).your_channels
        found = [m.session for m in (await waiting(db, ash, session=session)).messages]
        assert mine.unread == len(found), "find counts what waiting lists"
        return found

    assert [await waits_for(session) for session in ("one", "two", None)] == [["two"], ["one"], []]


async def test_a_session_keeping_its_own_pointer_reads_and_asks_from_it_without_moving_the_shared_place(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, wren, [ash])
    for text in ("one", "two", "three"):
        await post(db, wren, channel.id, text)
    await read(db, ash, channel.id, start=3)

    behind = await waiting(db, ash, places={channel.id: 2})
    page = await read(db, ash, channel.id, start=2, keep_place=True)
    caught_up = await waiting(db, ash, places={channel.id: page.next})

    assert [m.seq for m in behind.messages] == [3, 2] and [m.text for m in page.messages] == ["two", "three"]
    assert caught_up.messages == []
    assert [m.text for m in (await read(db, ash, channel.id)).messages] == ["three"], "the shared place stayed"


async def test_a_session_label_the_desk_cant_keep_is_refused(db):
    ash = await person(db, "ash")
    channel = await Channel.open(db, ash, [])

    for label in ("", "a\x00b", "half a \ud83d", "x" * 1000):
        assert (await post(db, ash, channel.id, "hello", session=label)).state == "refused"
        for asking in (waiting(db, ash, session=label), find(db, ash, session=label)):
            with pytest.raises(Refused):
                await asking
