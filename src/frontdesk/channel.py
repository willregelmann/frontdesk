"""Channel: a conversation among its members, only ever added to (docs/primitives/CHANNEL.md).

What someone can do with a channel, and what they are told about it, follows from how they stand to it. Every
operation names who is asking and which channel, and works out their standing from the channel as it is now.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Self
from uuid import UUID

import asyncpg

from frontdesk.identity import Identity
from frontdesk.message import ENVELOPE, Envelope, Message, named_session
from frontdesk.store import Closed, NoChannel, Refused, storable, wake


class Standing(StrEnum):
    """How an identity stands to a channel: the first of these that applies."""
    OWNER = "owner"
    MEMBER = "member"
    READER = "reader"   # the person answerable for an agent that is a member
    OUTSIDER = "outsider"


# Every channel, as $1 stands to it.
_SEEN = """
    SELECT c.id, c.description, c.listed, c.carried_by, c.closed_at IS NOT NULL AS closed, c.last_seq + 1 AS "end", me.place,
           CASE WHEN me.owner THEN 'owner' WHEN me.identity IS NOT NULL THEN 'member'
                WHEN cardinality(answered_for.names) > 0 THEN 'reader' ELSE 'outsider' END AS standing,
           CASE WHEN me.identity IS NULL THEN answered_for.names ELSE '{}' END AS reading_for
    FROM channels c
    LEFT JOIN members me ON me.channel = c.id AND me.identity = $1 AND me.left_at IS NULL
    CROSS JOIN LATERAL (SELECT ARRAY(
        SELECT i.name FROM members m JOIN identities i ON i.id = m.identity
        WHERE m.channel = c.id AND m.left_at IS NULL AND i.answerable = $1 ORDER BY i.name) AS names) answered_for
"""


@dataclass(frozen=True)
class Channel:
    """A channel as one identity stands to it, at the moment they asked."""
    id: str
    description: str
    listed: bool
    carried_by: str | None    # the connector that carries it to and from a chat elsewhere
    closed: bool
    end: int                  # the place just past the last message
    standing: Standing
    place: int | None         # a member's own: the next message they have not read past
    reading_for: list[str]    # a reader's agents in the channel

    @classmethod
    def _from(cls, row: asyncpg.Record) -> Self:
        fields = {field: row[field] for field in cls.__dataclass_fields__}
        return cls(**{**fields, "standing": Standing(row["standing"])})

    @classmethod
    async def open(cls, db: asyncpg.Connection, by: Identity, others: list[Identity], description: str = "",
                   listed: bool = False, carried_by: str | None = None) -> Channel:
        """Open a channel. Its owners are whoever opened it and everyone they named."""
        if not storable(description):
            raise Refused("a channel's description can't contain NUL or half of a surrogate pair")
        everyone = {identity.id: identity for identity in [by, *others]}
        id = "ch_" + secrets.token_hex(6)
        async with Identity.staying(db, everyone.values()):
            await db.execute("INSERT INTO channels (id, description, listed, opened_by, carried_by) "
                             "VALUES ($1, $2, $3, $4, $5)", id, description, listed, by.id, carried_by)
            await db.executemany("INSERT INTO members (channel, identity, owner) VALUES ($1, $2, true)",
                                 [(id, member) for member in everyone])
        return await cls.seen_by(db, by, id)

    @classmethod
    async def seen_by(cls, db: asyncpg.Connection, who: Identity, id: str) -> Channel:
        """The channel as ``who`` stands to it. An outsider sees only a listed one."""
        row = await db.fetchrow(_SEEN + " WHERE c.id = $2", who.id, id) if storable(id) else None
        channel = cls._from(row) if row else None
        if channel is None or (channel.standing is Standing.OUTSIDER and not channel.listed):
            raise NoChannel(id)
        return channel

    @classmethod
    async def readable(cls, db: asyncpg.Connection, who: Identity, id: str) -> Channel:
        """The channel, for someone who may read it: a member, or the person answerable for one."""
        channel = await cls.seen_by(db, who, id)
        if channel.standing is Standing.OUTSIDER:
            raise channel._turned_away()
        return channel

    @classmethod
    async def known_to(cls, db: asyncpg.Connection, who: Identity, session: str | None = None) -> list[Listing]:
        """Every channel ``who`` can read, and every listed one they could join."""
        rows = await db.fetch(_LISTINGS, who.id, named_session(session))
        return [Listing._from(row) for row in rows]

    @classmethod
    async def waiting_for(cls, db: asyncpg.Connection, who: Identity, session: str | None, places: Mapping[str, int],
                          limit: int) -> list[Envelope]:
        """The newest messages ``who`` hasn't taken in, newest first, from every channel they are a member of.
        ``places`` stand in for the places the desk keeps in the channels it names. Moves nobody's place."""
        known = {id: place for id, place in places.items() if storable(id)}
        rows = await db.fetch(_WAITING, who.id, named_session(session), list(known), list(known.values()), limit)
        return [Envelope.from_row(row) for row in rows]

    @classmethod
    @asynccontextmanager
    async def _changing(cls, db: asyncpg.Connection, who: Identity, id: str) -> AsyncIterator[Channel]:
        """The channel as ``who`` stands to it, held so nothing about it changes until the change commits.
        Whoever is waiting on the channel is then woken, to see it as it has become."""
        if not storable(id):
            raise NoChannel(id)
        async with db.transaction():
            # A statement of its own: one that waits for the lock goes on to see the members as they were before
            # it waited, so standing has to be read by the next one.
            await db.execute("SELECT 1 FROM channels WHERE id = $1 FOR UPDATE", id)
            yield await cls.seen_by(db, who, id)
            await wake(db, id)

    @property
    def joinable(self) -> bool:
        return self.listed and not self.closed

    @property
    def _is_member(self) -> bool:
        return self.standing in (Standing.OWNER, Standing.MEMBER)

    def _turned_away(self) -> Refused:
        """What an outsider to a listed channel is told when they ask for what its members have."""
        return Closed(self.id) if self.closed else Refused(
            f"you aren't a member of {self.id}: it is listed, so join it first")

    def _refuse_unless_member(self, what: str) -> None:
        if self.standing is Standing.OUTSIDER:
            raise self._turned_away()
        if not self._is_member:
            raise Refused(f"only a member of {self.id} can {what}")

    def _refuse_unless_owner(self) -> None:
        if self.standing is not Standing.OWNER:
            raise Refused(f"only an owner of {self.id} can do that")

    def _refuse_if_closed(self) -> None:
        if self.closed:
            raise Closed(self.id)

    @classmethod
    async def invite(cls, db: asyncpg.Connection, by: Identity, id: str, who: Identity) -> None:
        """Any member can invite someone, and being invited makes them a member at once."""
        async with Identity.staying(db, [who]), cls._changing(db, by, id) as channel:
            channel._refuse_unless_member("invite")
            channel._refuse_if_closed()
            await cls._add(db, id, who)

    @classmethod
    async def join(cls, db: asyncpg.Connection, who: Identity, id: str) -> None:
        async with Identity.staying(db, [who]), cls._changing(db, who, id) as channel:
            channel._refuse_if_closed()
            if not channel.listed and not channel._is_member:
                raise Refused(f"{id} isn't listed: a member has to invite you")
            await cls._add(db, id, who)

    @staticmethod
    async def _add(db: asyncpg.Connection, id: str, who: Identity) -> None:
        await db.execute(
            "INSERT INTO members (channel, identity, owner) VALUES ($1, $2, false) "
            "ON CONFLICT (channel, identity) DO UPDATE SET left_at = NULL, joined_at = now() "
            "WHERE members.left_at IS NOT NULL", id, who.id)

    @classmethod
    async def leave(cls, db: asyncpg.Connection, who: Identity, id: str) -> None:
        """Leave a channel. If no owner is left, whoever has been a member longest becomes one, and if no member
        is left, the channel closes."""
        async with cls._changing(db, who, id) as channel:
            if not channel._is_member:
                raise Refused(f"you aren't a member of {id}")
            await cls._drop(db, id, who)
            await db.execute(
                "UPDATE members SET owner = true WHERE channel = $1 AND identity = ("
                "SELECT identity FROM members WHERE channel = $1 AND left_at IS NULL "
                "ORDER BY joined_at, identity LIMIT 1) "
                "AND NOT EXISTS (SELECT 1 FROM members WHERE channel = $1 AND left_at IS NULL AND owner)", id)
            await db.execute(
                "UPDATE channels SET closed_at = now() WHERE id = $1 AND closed_at IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM members WHERE channel = $1 AND left_at IS NULL)", id)

    @classmethod
    async def leave_all(cls, db: asyncpg.Connection, who: Identity) -> None:
        """Leave every channel, always in the same order, so that two identities leaving at once never wait on each
        other."""
        for row in await db.fetch(
                "SELECT channel FROM members WHERE identity = $1 AND left_at IS NULL ORDER BY channel", who.id):
            await cls.leave(db, who, row["channel"])

    @classmethod
    async def remove(cls, db: asyncpg.Connection, by: Identity, id: str, who: Identity) -> None:
        async with cls._changing(db, by, id) as channel:
            channel._refuse_unless_owner()
            owner = await db.fetchval(
                "SELECT owner FROM members WHERE channel = $1 AND identity = $2 AND left_at IS NULL", id, who.id)
            if owner is None:
                raise Refused(f"{who.name} isn't a member of {id}")
            if owner:
                raise Refused("owners can't remove each other")
            await cls._drop(db, id, who)

    @staticmethod
    async def _drop(db: asyncpg.Connection, id: str, who: Identity) -> None:
        # Their place stays with the row, so someone who comes back carries on from it, as a member and not an owner.
        await db.execute("UPDATE members SET left_at = now(), owner = false WHERE channel = $1 AND identity = $2",
                         id, who.id)

    @classmethod
    async def set_listed(cls, db: asyncpg.Connection, by: Identity, id: str, listed: bool) -> None:
        async with cls._changing(db, by, id) as channel:
            channel._refuse_unless_owner()
            await db.execute("UPDATE channels SET listed = $2 WHERE id = $1", id, listed)

    @classmethod
    async def close(cls, db: asyncpg.Connection, by: Identity, id: str) -> None:
        async with cls._changing(db, by, id) as channel:
            channel._refuse_unless_owner()
            await db.execute("UPDATE channels SET closed_at = coalesce(closed_at, now()) WHERE id = $1", id)

    async def refuse_post(self, db: asyncpg.Connection, *, answers: int | None, for_members: list[UUID]) -> None:
        """Refuse a message that whoever sees the channel as this can't post in it."""
        self._refuse_unless_member("post")
        self._refuse_if_closed()
        strangers = await db.fetchval(
            "SELECT string_agg(name, ', ' ORDER BY name) FROM identities WHERE id = ANY ($2) AND id NOT IN "
            "(SELECT identity FROM members WHERE channel = $1 AND left_at IS NULL)", self.id, for_members)
        if strangers:
            raise Refused(f"not members of {self.id}: {strangers}")
        if answers is not None and not 1 <= answers < self.end:
            raise Refused(f"there is no message {answers} in {self.id} for it to answer")

    @classmethod
    async def append(cls, db: asyncpg.Connection, sender: Identity, id: str, text: str, *, answers: int | None,
                     arrive: str, for_members: list[UUID], session: str | None, sender_place: int | None = None,
                     held_until: datetime | None = None) -> UUID:
        """Add a message at the end, in the one order every member reads. Returns the message's id. One that was held
        was written when its sender's place was ``sender_place``."""
        async with cls._changing(db, sender, id) as channel:
            await channel.refuse_post(db, answers=answers, for_members=for_members)
            message = await Message.add(db, id, channel.end, sender.id, text, answers=answers, arrive=arrive,
                                        for_members=for_members, sender_place=sender_place or channel.place,
                                        session=session, held_until=held_until)
            await db.execute("UPDATE channels SET last_seq = $2 WHERE id = $1", id, channel.end)
            return message

    def within(self, pointer: int) -> int:
        """The pointer, kept inside the channel: one past the end would take in messages not posted yet."""
        return max(1, min(pointer, self.end))

    async def first_since(self, db: asyncpg.Connection, since: datetime) -> int:
        """The place of the first message posted at or after ``since``."""
        first = await db.fetchval("SELECT min(seq) FROM messages WHERE channel = $1 AND posted_at >= $2",
                                  self.id, since)
        return first or self.end

    @classmethod
    async def move_place(cls, db: asyncpg.Connection, who: Identity, id: str, place: int) -> None:
        """Move a member's place: everything before it is taken in. Nobody else has a place to move."""
        channel = await cls.readable(db, who, id)
        await db.execute("UPDATE members SET place = $3 WHERE channel = $1 AND identity = $2 AND left_at IS NULL",
                         id, who.id, channel.within(place))

    @classmethod
    async def taken_in(cls, db: asyncpg.Connection, who: Identity, id: str, seq: int) -> tuple[list[str], list[str]]:
        """Which members other than ``who`` have read past message ``seq``, and which haven't yet. Said only to
        someone who can read the channel."""
        await cls.readable(db, who, id)
        rows = await db.fetch(
            "SELECT i.name, m.place > $2 AS taken_in FROM members m JOIN identities i ON i.id = m.identity "
            "WHERE m.channel = $1 AND m.left_at IS NULL AND m.identity <> $3 ORDER BY i.name", id, seq, who.id)
        return [r["name"] for r in rows if r["taken_in"]], [r["name"] for r in rows if not r["taken_in"]]


@dataclass(frozen=True)
class Listing(Channel):
    """A channel as it is shown to someone looking for one."""
    owners: list[str]
    members: list[str]
    unread: int | None    # for a member: what is waiting for them


def _waits(place: str) -> str:
    """Whether a message m is waiting for identity $1, in its session $2, when their place in its channel is
    ``place``. Their own message is, when both it and they say which session they are and the two differ, or when they
    held it."""
    return f"m.seq >= {place} AND (m.sender <> $1 OR m.session <> $2 OR m.held_until IS NOT NULL)"


_LISTINGS = f"""
    SELECT seen.*,
           ARRAY(SELECT i.name FROM members m JOIN identities i ON i.id = m.identity
                 WHERE m.channel = seen.id AND m.left_at IS NULL AND m.owner ORDER BY i.name) AS owners,
           ARRAY(SELECT i.name FROM members m JOIN identities i ON i.id = m.identity
                 WHERE m.channel = seen.id AND m.left_at IS NULL ORDER BY i.name) AS members,
           CASE WHEN seen.place IS NOT NULL THEN (
               SELECT count(*) FROM messages m WHERE m.channel = seen.id AND {_waits("seen.place")}) END AS unread
    FROM ({_SEEN}) seen
    WHERE seen.standing <> 'outsider' OR (seen.listed AND NOT seen.closed)
    ORDER BY seen.id
"""

_WAITING = f"""
    SELECT {ENVELOPE}
    FROM members me
    LEFT JOIN unnest($3::text[], $4::bigint[]) AS own (channel, place) ON own.channel = me.channel
    CROSS JOIN LATERAL (
        SELECT * FROM messages m WHERE m.channel = me.channel AND {_waits("coalesce(own.place, me.place)")}
        ORDER BY m.seq DESC LIMIT $5) m
    JOIN identities s ON s.id = m.sender
    WHERE me.identity = $1 AND me.left_at IS NULL
    ORDER BY m.posted_at DESC, m.channel, m.seq DESC LIMIT $5
"""
