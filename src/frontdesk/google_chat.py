"""Google Chat: a connector that carries an agent's direct messages there (docs/interfaces/CONNECTORS.md).

Each agent has a Google Chat app of its own, so it is itself there. Google calls the desk for what someone writes to the
app, signed as that app's, and names their Google account. The desk posts it as the person that account belongs to.
Everything else in the channel is sent to Google Chat by the app, in order and from where it left off.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any

import anyio
import asyncpg
from anyio.to_thread import run_sync
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2 import id_token, service_account
from requests import RequestException
from starlette.requests import Request as Asked
from starlette.responses import JSONResponse, Response

from frontdesk.channel import Channel
from frontdesk.deliver import Arrivals
from frontdesk.identity import Identity
from frontdesk.message import Message
from frontdesk.post import post
from frontdesk.store import Refused, wake

log = logging.getLogger(__name__)

NAME = "google-chat"
PATH = "/connectors/google-chat/{person}/{agent}"
OPENED = "google-chat-spaces"    # the topic woken when there is another channel to carry
LONGEST_WAIT = 60                # seconds between looks at what there is to send
RETRY_FIRST, RETRY_LONGEST = 2, 300   # seconds before sending is tried again: doubling, and the most
MOST_SENT = 7_500                # characters in one message: Google takes 32,000 bytes, and one can be 4
SENDING = 30                     # seconds Google has to take one


@dataclass(frozen=True)
class App:
    """An agent's own Google Chat app, from the Google Cloud project it is configured in."""
    project_number: str
    key: Mapping[str, str]   # its service account's, as Google gives it

    @property
    def signs_as(self) -> str:
        """The account Google signs this app's requests with."""
        return f"service-{self.project_number}@gcp-sa-gsuiteaddons.iam.gserviceaccount.com"


class NotTaken(Exception):
    """Google answered and won't take a message: sending the same again would change nothing."""


class NotReached(Exception):
    """Google couldn't be asked, or says no for now."""


class Google:
    """Google, as each agent's app."""

    def __init__(self, apps: Mapping[str, App]):
        self.apps = apps
        self._sessions: dict[str, AuthorizedSession] = {}

    async def signed_by(self, token: str, audience: str) -> str | None:
        """The account that Google says signed a request to ``audience``, or None."""
        try:
            claims = await run_sync(id_token.verify_oauth2_token, token, Request(), audience)
        except (ValueError, GoogleAuthError):
            return None
        return claims.get("email") if claims.get("email_verified") else None

    async def send(self, agent: str, space: str, text: str, request: str) -> str:
        """Send a message as an agent's app. Returns what Google calls it. Sent again as the same ``request``, it is there
        once."""
        return await run_sync(self._send, agent, space, text, request)

    def _send(self, agent: str, space: str, text: str, request: str) -> str:
        if agent not in self._sessions:
            self._sessions[agent] = AuthorizedSession(service_account.Credentials.from_service_account_info(
                self.apps[agent].key, scopes=["https://www.googleapis.com/auth/chat.bot"]))
        try:
            answer = self._sessions[agent].post(f"https://chat.googleapis.com/v1/{space}/messages", json={"text": text},
                                                params={"requestId": request}, timeout=SENDING)
        except (RequestException, GoogleAuthError) as lost:
            raise NotReached(str(lost)) from lost
        if answer.status_code == 400:
            raise NotTaken(answer.text)
        if not answer.ok:
            raise NotReached(f"{answer.status_code} {answer.text}")
        return answer.json()["name"]


class GoogleChat:
    def __init__(self, pool: asyncpg.Pool, arrivals: Arrivals, google: Google, people: Mapping[str, str], base_url: str):
        self.pool, self.arrivals, self.google, self.people, self.base_url = pool, arrivals, google, people, base_url
        self._again: dict[str, tuple[float, float]] = {}   # when to try a channel again that failed, and the wait after

    # -- in -------------------------------------------------------------------------------------------

    async def receive(self, request: Asked) -> Response:
        """What Google calls when something happens in a conversation with an agent's app. What this returns is said there
        by the app."""
        agent = "{person}/{agent}".format(**request.path_params)
        app = self.google.apps.get(agent)
        if app is None:
            return Response(status_code=404)
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        address = self.base_url + PATH.format(**request.path_params)
        if await self.google.signed_by(token, address) != app.signs_as:
            return Response(status_code=401)
        try:
            said = await self._happened(agent, (await request.json()).get("chat") or {})
        except Refused as refusal:
            said = f"This wasn't passed on: {refusal}."
        return JSONResponse({"hostAppDataAction": {"chatDataAction": {"createMessageAction": {"message": {"text": said}}}}}
                            if said else {})

    async def _happened(self, agent: str, event: dict[str, Any]) -> str | None:
        match event:
            case {"removedFromSpacePayload": {"space": {"name": space}}}:
                await self.pool.execute("UPDATE google_chat_spaces SET removed_at = now() WHERE space = $2 AND agent = "
                                        "(SELECT id FROM identities WHERE name = $1)", agent, space)
                return None
            case {"addedToSpacePayload": {"space": space}, "user": user}:
                message = None
            case {"messagePayload": {"space": space, "message": message}, "user": user}:
                pass
            case _:
                log.info("Google Chat sent %s something that isn't carried: %s", agent, ", ".join(event))
                return None
        if space.get("spaceType") != "DIRECT_MESSAGE" and space.get("type") != "DM":
            raise Refused("an agent can be reached only in a direct message here")
        async with self.pool.acquire() as db:
            person = await Identity.named(db, self.people.get(user["name"], ""))
            if person is None:
                raise Refused(f"this desk doesn't know whose Google account {user['name']} is. Whoever runs it can say")
            [to] = await Identity.resolve(db, [agent])
            channel = await self._channel(db, to, person, space["name"])
            return await self._post(db, person, channel, message) if message else None

    async def _channel(self, db: asyncpg.Connection, agent: Identity, person: Identity, space: str) -> str:
        """The channel that carries a conversation, opened if there is none or it was closed."""
        async with db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtext($1))", space)   # Google can call twice at once
            found = await db.fetchval(
                "UPDATE google_chat_spaces s SET removed_at = NULL FROM channels c WHERE c.id = s.channel "
                "AND c.closed_at IS NULL AND s.agent = $1 AND s.space = $2 RETURNING s.channel", agent.id, space)
            if found is None:
                found = (await Channel.open(db, person, [agent], f"{person.name} and {agent.name} in Google Chat",
                                            carried_by=NAME)).id
                await db.execute(
                    "INSERT INTO google_chat_spaces (agent, space, channel) VALUES ($1, $2, $3) ON CONFLICT (agent, space) "
                    "DO UPDATE SET channel = $3, next = 1, removed_at = NULL", agent.id, space, found)
            await wake(db, OPENED)
            return found

    async def _post(self, db: asyncpg.Connection, person: Identity, channel: str, message: dict[str, Any]) -> str | None:
        """Post what a person wrote. Returns what they are to be told about it, if anything."""
        text, left_out = message.get("text", ""), bool(message.get("attachment"))
        if not text.strip():
            raise Refused("only text is carried")
        quoted = (message.get("quotedMessageMetadata") or {}).get("name")
        async with db.transaction():
            answers = await db.fetchval("SELECT m.seq FROM google_chat_messages g JOIN messages m ON m.id = g.message "
                                        "WHERE g.name = $1 AND m.channel = $2", quoted, channel)
            posted = await post(db, person, channel, text, answers=answers, attempt=f"{NAME} {message['name']}")
            if posted.state == "accepted":
                await db.execute("INSERT INTO google_chat_messages SELECT $1, id FROM messages WHERE channel = $2 AND seq = $3 "
                                 "ON CONFLICT DO NOTHING", message["name"], posted.channel, posted.seq)
        if posted.state == "refused":
            raise Refused(posted.reason)
        return "Your words were passed on, and what you attached wasn't: only text is carried." if left_out else None

    # -- out ------------------------------------------------------------------------------------------

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """What is posted in the channels this carries goes to Google Chat for as long as this is open."""
        if not self.google.apps:
            yield
            return
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(self._carry)
            yield
            tasks.cancel_scope.cancel()

    async def _carry(self) -> None:
        carried: set[str] = set()
        while True:
            try:
                with self.arrivals.watch(OPENED, *carried) as more:
                    found = {row["channel"] for row in await self.pool.fetch(
                        "SELECT s.channel FROM google_chat_spaces s JOIN identities i ON i.id = s.agent "
                        "WHERE s.removed_at IS NULL AND i.name = ANY ($1)", list(self.google.apps))}
                    if found != carried:
                        carried = found
                        continue   # to watch them before looking at what is in them
                    for channel in carried:
                        await self._send_waiting(channel)
                    again = min((at for at, _ in self._again.values()), default=float("inf")) - time.monotonic()
                    with anyio.move_on_after(max(0, min(again, LONGEST_WAIT))):
                        await more.wait()
            except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
                log.exception("nothing can be sent to Google Chat: trying again in %s s", RETRY_FIRST)
                await anyio.sleep(RETRY_FIRST)

    async def _send_waiting(self, channel: str) -> None:
        """Send everything in a channel that isn't in Google Chat yet. One that can't be sent holds up only its own channel,
        and nothing after it goes first."""
        at, wait = self._again.get(channel, (0, RETRY_FIRST))
        if time.monotonic() < at:
            return
        try:
            while await self._send_next(channel):
                pass
            self._again.pop(channel, None)
        except NotReached as failure:
            log.warning("a message in %s can't be sent to Google Chat: trying again in %s s (%s)", channel, wait, failure)
            self._again[channel] = time.monotonic() + wait, min(wait * 2, RETRY_LONGEST)

    async def _send_next(self, channel: str) -> bool:
        """Send the next message. False when there is none, or another replica is sending it."""
        async with self.pool.acquire() as db, db.transaction():
            to = await db.fetchrow(
                "SELECT s.space, s.next, i.name AS agent FROM google_chat_spaces s JOIN identities i ON i.id = s.agent "
                "WHERE s.channel = $1 AND s.removed_at IS NULL FOR UPDATE OF s SKIP LOCKED", channel)
            found = await Message.in_channel(db, channel, to["next"], 1) if to else []
            if not found:
                return False
            [message] = found
            if not await db.fetchval("SELECT EXISTS (SELECT 1 FROM google_chat_messages WHERE message = $1)", message.id):
                names = await self._send(to["agent"], to["space"], message)
                await db.executemany("INSERT INTO google_chat_messages VALUES ($1, $2) ON CONFLICT DO NOTHING",
                                     [(name, message.id) for name in names])
            await db.execute("UPDATE google_chat_spaces SET next = $2 WHERE channel = $1", channel, message.seq + 1)
            return True

    async def _send(self, agent: str, space: str, message: Message) -> list[str]:
        """Send one message, in as many parts as it takes. The app is the agent, so anyone else is named."""
        text = message.text if message.sender_name == agent else f"*{message.sender_name}:* {message.text}"
        send = partial(self.google.send, agent, space)
        try:
            return [await send(text[start:start + MOST_SENT], f"{message.id}-{start}")
                    for start in range(0, len(text), MOST_SENT)]
        except NotTaken as refusal:
            log.error("Google Chat won't take message %s of %s: %s", message.seq, message.channel, refusal)
            return [await send(f"A message from {message.sender_name} can't be shown here. It is message {message.seq} in "
                               f"{message.channel} at Front Desk.", f"{message.id}-refused")]
