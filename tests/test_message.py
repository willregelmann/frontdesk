"""docs/primitives/MESSAGE.md and docs/capabilities/POST.md"""

import asyncio

import pytest
from conftest import person

from frontdesk.channel import Channel
from frontdesk.post import post, what_became
from frontdesk.read import read
from frontdesk.store import Refused


async def test_every_message_says_who_sent_it_and_which_channel_it_is_in(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    await post(db, ash, channel.id, "hello")

    [message] = (await read(db, wren, channel.id)).messages
    assert (message.sender_name, message.channel) == ("ash", channel.id)


async def test_what_became_of_a_message_accepted_taken_in_or_refused(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren, kestrel])
    accepted = await post(db, ash, channel.id, "is anyone there?")

    became = await what_became(db, ash, accepted.attempt)
    assert (became.state, became.taken_in_by, became.not_yet) == ("accepted", [], ["kestrel", "wren"])

    page = await read(db, wren, channel.id)
    await read(db, wren, channel.id, start=page.next)
    became = await what_became(db, ash, accepted.attempt)
    assert (became.taken_in_by, became.not_yet) == (["wren"], ["kestrel"])

    refused = await post(db, ash, "ch_nowhere", "lost")
    assert (await what_became(db, ash, refused.attempt)).state == "refused"


async def test_every_attempt_to_post_leaves_a_record_including_refused_ones_with_why(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren])

    attempts = [await post(db, kestrel, channel.id, "not a member"),
                await post(db, ash, channel.id, "   "),
                await post(db, ash, channel.id, "for a stranger", for_members=["nobody"]),
                await post(db, ash, channel.id, "answering nothing", answers=99),
                await post(db, ash, channel.id, "answering nothing", answers=10**30),
                await post(db, ash, channel.id, "half a \ud83d character"),
                await post(db, ash, channel.id, "a \x00 in it"),
                await post(db, ash, "ch_\x00", "no such channel"),
                await post(db, ash, channel.id, "nobody's name", for_members=["\x00"]),
                await post(db, ash, channel.id, "", attempt="any name \x00" * 1000)]

    for attempt in attempts:
        record = await what_became(db, kestrel if attempt is attempts[0] else ash, attempt.attempt)
        assert record.state == "refused" and record.reason


async def test_a_post_record_is_only_the_senders_to_look_up(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    posted = await post(db, ash, channel.id, "mine")

    with pytest.raises(Refused):
        await what_became(db, wren, posted.attempt)


async def test_a_message_is_in_its_channel_once_however_many_times_posting_was_retried(pool, db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])

    async def attempt():
        async with pool.acquire() as connection:
            return await post(connection, ash, channel.id, "once", attempt="the one")

    results = await asyncio.gather(*(attempt() for _ in range(5)))
    results.append(await attempt())

    assert {(r.state, r.seq) for r in results} == {("accepted", 1)}
    assert [m.text for m in (await read(db, wren, channel.id)).messages] == ["once"]


async def test_an_attempt_that_was_refused_has_the_same_outcome_when_made_again(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [])
    refused = await post(db, wren, channel.id, "let me in", attempt="hello")
    await Channel.invite(db, ash, channel.id, wren)

    assert await post(db, wren, channel.id, "let me in", attempt="hello") == refused
    assert (await read(db, ash, channel.id)).messages == []


async def test_one_senders_names_for_attempts_never_meet_anothers(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    await post(db, ash, channel.id, "ash's", attempt="1")
    await post(db, wren, channel.id, "wren's", attempt="1")

    assert [m.text for m in (await read(db, wren, channel.id)).messages] == ["ash's", "wren's"]
    assert ((await what_became(db, ash, "1")).seq, (await what_became(db, wren, "1")).seq) == (1, 2)


async def test_an_answer_says_which_message_it_answers_and_is_in_the_same_channel(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    here, there = await Channel.open(db, ash, [wren]), await Channel.open(db, ash, [wren])
    await post(db, ash, here.id, "question")
    await post(db, ash, there.id, "elsewhere")
    await post(db, ash, there.id, "elsewhere again")

    answer = await post(db, wren, here.id, "answer", answers=1)
    [message] = (await read(db, ash, here.id, start=answer.seq)).messages
    assert message.answers_seq == 1
    assert (await post(db, wren, here.id, "answers nothing here", answers=3)).state == "refused"


async def test_a_message_carries_the_senders_place_when_it_was_posted(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    await post(db, ash, channel.id, "one")
    await post(db, ash, channel.id, "two")
    page = await read(db, wren, channel.id, limit=1)
    await read(db, wren, channel.id, start=page.next)

    answer = await post(db, wren, channel.id, "about one", answers=1)

    [message] = (await read(db, ash, channel.id, start=answer.seq)).messages
    assert message.sender_place == 2


async def test_wake_and_named_members_are_hints_that_never_change_who_reads(db):
    ash, wren, kestrel = await person(db, "ash"), await person(db, "wren"), await person(db, "kestrel")
    channel = await Channel.open(db, ash, [wren, kestrel])
    await post(db, ash, channel.id, "for wren, later", arrive="wait", for_members=["wren"])

    for reader in (wren, kestrel):
        [message] = (await read(db, reader, channel.id)).messages
        assert (message.arrive, message.for_names) == ("wait", ["wren"])


async def test_who_took_a_message_in_is_said_only_to_someone_who_can_read_its_channel(db):
    ash, wren = await person(db, "ash"), await person(db, "wren")
    channel = await Channel.open(db, ash, [wren])
    said = await post(db, ash, channel.id, "before I go")
    await Channel.leave(db, ash, channel.id)
    await read(db, wren, channel.id, start=2)

    became = await what_became(db, ash, said.attempt)

    assert (became.state, became.taken_in_by, became.not_yet) == ("accepted", None, None)
