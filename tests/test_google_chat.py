"""Google Chat as a connector (docs/interfaces/CONNECTORS.md), with only Google itself stood in for."""

import asyncio
import itertools
from contextlib import asynccontextmanager

import pytest

from frontdesk.channel import Channel
from frontdesk.find import find
from frontdesk.google_chat import App, Google, NotReached, NotTaken
from frontdesk.message import Message
from frontdesk.post import post, what_became
from conftest import FakeGitHub, person, running

ASH, WILL = "will/ash", "users/1"
_names = itertools.count(1)


class FakeGoogle(Google):
    """Google, at the edge of the process. A token is ``<who signed it> <audience>``."""

    def __init__(self):
        super().__init__({ASH: App("77", {})})
        self.shown, self.requests, self.failing = [], {}, None

    async def signed_by(self, token, audience):
        signer, _, meant_for = token.partition(" ")
        return signer if meant_for == audience else None

    async def send(self, agent, space, text, request):
        if self.failing and (failure := self.failing(text)):
            raise failure
        if request not in self.requests:
            self.requests[request] = f"{space}/messages/out{len(self.requests)}"
            self.shown.append((agent, space, text))
        return self.requests[request]


class Chat:
    """Will's side of Google Chat."""

    def __init__(self, desk, google, db, will, ash):
        self.desk, self.google, self.db, self.will, self.ash = desk, google, db, will, ash

    async def call(self, event, user=WILL, signer=None, agent=ASH):
        path = f"/connectors/google-chat/{agent}"
        signer = signer or self.google.apps[ASH].signs_as
        answer = await self.desk.http.post(path, headers={"Authorization": f"Bearer {signer} {self.desk.base}{path}"},
                                           json={"chat": {"user": {"name": user}, **event}})
        if answer.status_code != 200:
            return answer.status_code
        return (answer.json() or {"hostAppDataAction": {"chatDataAction": {"createMessageAction": {"message": {
            "text": None}}}}})["hostAppDataAction"]["chatDataAction"]["createMessageAction"]["message"]["text"]

    async def write(self, text, space="spaces/dm", kind="DIRECT_MESSAGE", name=None, user=WILL, signer=None, **more):
        name = name or f"{space}/messages/in{next(_names)}"
        return await self.call({"messagePayload": {"space": {"name": space, "spaceType": kind},
                                                   "message": {"name": name, "text": text, **more}}}, user, signer)

    async def channels(self):
        return [c for c in (await find(self.db, self.ash)).your_channels if c.carried_by]

    async def messages(self):
        [channel] = await self.channels()
        return await Message.in_channel(self.db, channel.id, 1, 100)

    async def shows(self, *texts):
        async with asyncio.timeout(10):
            while len(self.google.shown) < len(texts):
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        assert [text for _, _, text in self.google.shown] == list(texts)


@pytest.fixture
async def chat(pool, db):
    will = await person(db, "will")
    ash = await will.register_agent(db, "ash")
    async with at_desk(pool, FakeGoogle()) as (desk, google):
        yield Chat(desk, google, db, will, ash)


@asynccontextmanager
async def at_desk(pool, google):
    async with running(pool, FakeGitHub(), google=google, chat_people={WILL: "will"}) as desk:
        yield desk, google


async def test_writing_to_an_agent_opens_a_channel_with_it(chat):
    assert await chat.write("hello") is None
    [channel], [message] = await chat.channels(), await chat.messages()
    assert (channel.carried_by, channel.members, channel.listed) == ("google-chat", ["will", ASH], False)
    assert (message.sender_name, message.text, message.arrive) == ("will", "hello", "wake")
    await chat.write("again")
    assert [m.text for m in await chat.messages()] == ["hello", "again"]


async def test_adding_an_agent_and_writing_at_once_open_one_channel(chat):
    space = {"name": "spaces/dm", "spaceType": "DIRECT_MESSAGE"}
    await asyncio.gather(*[chat.call({"addedToSpacePayload": {"space": space}}) for _ in range(3)], chat.write("hello"))
    assert [m.text for m in await chat.messages()] == ["hello"]


async def test_only_what_google_signed_for_this_agents_app_is_believed(chat):
    assert await chat.write("hello", signer="service-78@gcp-sa-gsuiteaddons.iam.gserviceaccount.com") == 401
    assert await chat.call({}, agent="will/wren") == 404
    assert await chat.channels() == []


async def test_someone_the_desk_cant_match_is_told_that_nothing_was_passed_on(chat):
    assert "wasn't passed on" in (told := await chat.write("hello", user="users/2")) and "users/2" in told
    assert await chat.channels() == []


async def test_what_cant_be_carried_is_said_in_the_chat(chat):
    assert "only text" in await chat.write("", attachment=[{"name": "a"}])
    assert "what you attached wasn't" in await chat.write("look", attachment=[{"name": "a"}])
    assert "direct message" in await chat.write("hello", space="spaces/team", kind="SPACE")
    assert [m.text for m in await chat.messages()] == ["look"]


async def test_a_message_google_delivers_twice_is_there_once(chat):
    for _ in range(2):
        assert await chat.write("hello", name="spaces/dm/messages/x") is None
    assert len(await chat.messages()) == 1


async def test_what_is_posted_is_shown_in_the_chat_in_order_and_nothing_comes_back(chat):
    await chat.write("hello")
    [channel] = await chat.channels()
    await post(chat.db, chat.ash, channel.id, "hi")
    await post(chat.db, chat.will, channel.id, "from the desk")
    await post(chat.db, chat.ash, channel.id, "x" * 8000, arrive="wait")
    await chat.shows("hi", "*will:* from the desk", "x" * 7500, "x" * 500)
    assert {(agent, space) for agent, space, _ in chat.google.shown} == {(ASH, "spaces/dm")}


async def test_quoting_a_message_answers_it(chat):
    await chat.write("hello")
    [channel] = await chat.channels()
    await post(chat.db, chat.ash, channel.id, "which one?")
    await chat.shows("which one?")
    async with asyncio.timeout(5):    # it is recorded just after Google has it
        while not await chat.db.fetchval("SELECT count(*) FROM google_chat_messages WHERE name LIKE '%/out0'"):
            await asyncio.sleep(0.02)
    await chat.write("the first", quotedMessageMetadata={"name": "spaces/dm/messages/out0"})
    assert (await chat.messages())[-1].answers_seq == 2


async def test_a_read_google_cant_show_is_never_reported(chat):
    await chat.write("hello")
    [channel] = await chat.channels()
    posted = await post(chat.db, chat.ash, channel.id, "hi")
    await chat.shows("hi")
    assert (await what_became(chat.db, chat.ash, posted.attempt)).taken_in_by == []


async def test_nothing_is_lost_or_reordered_while_google_cant_be_reached(chat, monkeypatch):
    monkeypatch.setattr("frontdesk.google_chat.RETRY_FIRST", 0.1)
    await chat.write("hello")
    [channel] = await chat.channels()
    chat.google.failing = lambda text: NotReached("down")
    for text in ("one", "two"):
        await post(chat.db, chat.ash, channel.id, text)
    await asyncio.sleep(0.3)
    assert chat.google.shown == []
    chat.google.failing = None
    await chat.shows("one", "two")


async def test_a_message_google_wont_take_is_said_to_be_missing(chat):
    await chat.write("hello")
    [channel] = await chat.channels()
    chat.google.failing = lambda text: NotTaken("no") if text == "odd" else None
    await post(chat.db, chat.ash, channel.id, "odd")
    await post(chat.db, chat.ash, channel.id, "fine")
    await chat.shows(f"A message from {ASH} can't be shown here. It is message 2 in {channel.id} at Front Desk.", "fine")


async def test_a_connector_that_stops_leaves_its_channel_open_and_carries_on(pool, db):
    will = await person(db, "will")
    ash = await will.register_agent(db, "ash")
    async with at_desk(pool, FakeGoogle()) as (desk, google):
        chat = Chat(desk, google, db, will, ash)
        await chat.write("hello")
        await chat.call({"removedFromSpacePayload": {"space": {"name": "spaces/dm"}}})
    [channel] = await chat.channels()
    assert not channel.closed and (await post(db, ash, channel.id, "meanwhile")).state == "accepted"
    async with at_desk(pool, FakeGoogle()) as (desk, google):
        chat = Chat(desk, google, db, will, ash)
        await asyncio.sleep(0.3)
        assert google.shown == []
        await chat.write("back")
        await chat.shows("meanwhile")
        assert [c.id for c in await chat.channels()] == [channel.id]


async def test_a_closed_channel_is_followed_by_another(chat):
    await chat.write("hello")
    [first] = await chat.channels()
    await Channel.close(chat.db, chat.ash, first.id)
    await chat.write("still there?")
    [second] = [c for c in await chat.channels() if not c.closed]
    assert [m.text for m in await Message.in_channel(chat.db, second.id, 1, 10)] == ["still there?"]
