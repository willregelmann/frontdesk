"""Channel: a conversation among its members, only ever added to (docs/primitives/CHANNEL.md)."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import asyncpg

from frontdesk.identity import Identity
from frontdesk.message import Message
from frontdesk.store import Refused

ARRIVALS = "arrivals"
_COLUMNS = "id, description, listed, opened_by, closed_at IS NOT NULL AS closed, last_seq"


@dataclass(frozen=True)
class Member:
    identity: UUID
    name: str
    owner: bool
    place: int


@dataclass(frozen=True)
class Channel:
    id: str
    description: str
    listed: bool
    opened_by: UUID
    closed: bool
    last_seq: int

    @classmethod
    def _from(cls, row: asyncpg.Record) -> Channel:
        return cls(**{field: row[field] for field in cls.__dataclass_fields__})

    @classmethod
    async def open(cls, db: asyncpg.Connection, by: Identity, others: list[Identity], description: str = "",
                   listed: bool = False) -> Channel:
        """Open a channel. Its owners are whoever opened it and everyone they named."""
        everyone = {identity.id: identity for identity in [by, *others]}
        id = "ch_" + secrets.token_hex(6)
        async with db.transaction():
            await db.execute("INSERT INTO channels (id, description, listed, opened_by) VALUES ($1, $2, $3, $4)",
                             id, description, listed, by.id)
            await db.executemany("INSERT INTO members (channel, identity, owner) VALUES ($1, $2, true)",
                                 [(id, member) for member in everyone])
        return await cls.get(db, id)

    @classmethod
    async def get(cls, db: asyncpg.Connection, id: str, *, lock: bool = False) -> Channel:
        row = await db.fetchrow(f"SELECT {_COLUMNS} FROM channels WHERE id = $1" + (" FOR UPDATE" if lock else ""), id)
        if row is None:
            raise Refused(f"no channel {id!r}")
        return cls._from(row)

    async def members(self, db: asyncpg.Connection) -> list[Member]:
        rows = await db.fetch(
            "SELECT m.identity, i.name, m.owner, m.place FROM members m JOIN identities i ON i.id = m.identity "
            "WHERE m.channel = $1 AND m.left_at IS NULL ORDER BY i.name", self.id)
        return [Member(**dict(row)) for row in rows]

    async def member(self, db: asyncpg.Connection, who: Identity) -> Member | None:
        return next((m for m in await self.members(db) if m.identity == who.id), None)

    async def readable_by(self, db: asyncpg.Connection, who: Identity) -> bool:
        """Members read a channel, and so does the person answerable for any agent in it."""
        return await db.fetchval(
            "SELECT EXISTS (SELECT 1 FROM members m JOIN identities i ON i.id = m.identity "
            "WHERE m.channel = $1 AND m.left_at IS NULL AND (m.identity = $2 OR i.answerable = $2))",
            self.id, who.id)

    def _refuse_if_closed(self) -> None:
        if self.closed:
            raise Refused(f"channel {self.id} is closed")

    async def _refuse_unless_owner(self, db: asyncpg.Connection, by: Identity) -> None:
        member = await self.member(db, by)
        if member is None or not member.owner:
            raise Refused(f"only an owner of {self.id} can do that")

    async def _add(self, db: asyncpg.Connection, who: Identity) -> None:
        await db.execute(
            "INSERT INTO members (channel, identity, owner) VALUES ($1, $2, false) "
            "ON CONFLICT (channel, identity) DO UPDATE SET left_at = NULL, joined_at = now() "
            "WHERE members.left_at IS NOT NULL", self.id, who.id)

    async def invite(self, db: asyncpg.Connection, by: Identity, who: Identity) -> None:
        """Any member can invite someone, and being invited makes them a member at once."""
        self._refuse_if_closed()
        if await self.member(db, by) is None:
            raise Refused(f"only a member of {self.id} can invite")
        await self._add(db, who)

    async def join(self, db: asyncpg.Connection, who: Identity) -> None:
        if not self.listed and await self.member(db, who) is None:
            raise Refused(f"no listed channel {self.id!r}")   # an unlisted channel isn't found from outside
        self._refuse_if_closed()
        await self._add(db, who)

    async def leave(self, db: asyncpg.Connection, who: Identity) -> None:
        if await self.member(db, who) is None:
            raise Refused(f"you aren't a member of {self.id}")
        await self._drop(db, who)

    async def remove(self, db: asyncpg.Connection, by: Identity, who: Identity) -> None:
        await self._refuse_unless_owner(db, by)
        member = await self.member(db, who)
        if member is None:
            raise Refused(f"{who.name} isn't a member of {self.id}")
        if member.owner:
            raise Refused("owners can't remove each other")
        await self._drop(db, who)

    async def _drop(self, db: asyncpg.Connection, who: Identity) -> None:
        # Owners are the members a channel was opened with: someone who leaves and comes back is a member.
        await db.execute("UPDATE members SET left_at = now(), owner = false WHERE channel = $1 AND identity = $2",
                         self.id, who.id)

    async def set_listed(self, db: asyncpg.Connection, by: Identity, listed: bool) -> None:
        await self._refuse_unless_owner(db, by)
        await db.execute("UPDATE channels SET listed = $2 WHERE id = $1", self.id, listed)

    async def close(self, db: asyncpg.Connection, by: Identity) -> None:
        await self._refuse_unless_owner(db, by)
        await db.execute("UPDATE channels SET closed_at = coalesce(closed_at, now()) WHERE id = $1", self.id)

    async def append(self, db: asyncpg.Connection, sender: Identity, id: UUID, text: str, *, answers: int | None,
                     arrive: str, for_members: list[Identity]) -> Message:
        """Add a message at the end. Call inside a transaction, on a channel got with ``lock=True``, so
        every message gets the next place in the one order."""
        self._refuse_if_closed()
        members = {m.identity: m for m in await self.members(db)}
        if sender.id not in members:
            raise Refused(f"only members post to {self.id}")
        strangers = [i.name for i in for_members if i.id not in members]
        if strangers:
            raise Refused(f"not members of {self.id}: {', '.join(strangers)}")
        answered = None
        if answers is not None:
            answered = await db.fetchval("SELECT id FROM messages WHERE channel = $1 AND seq = $2", self.id, answers)
            if answered is None:
                raise Refused(f"there is no message {answers} in {self.id} for it to answer")
        seq = await db.fetchval("UPDATE channels SET last_seq = last_seq + 1 WHERE id = $1 RETURNING last_seq",
                                self.id)
        await db.execute(
            "INSERT INTO messages (id, channel, seq, sender, text, answers, arrive, for_members, sender_place) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
            id, self.id, seq, sender.id, text, answered, arrive, [i.id for i in for_members],
            members[sender.id].place)
        # Postgres sends a notification when the transaction commits, so nobody is woken for a message that
        # was never added.
        await db.execute("SELECT pg_notify($1, $2)", ARRIVALS, self.id)
        return await Message.get(db, id)

    async def start_at(self, db: asyncpg.Connection, since: datetime) -> int:
        """The place of the first message posted at or after ``since``."""
        first = await db.fetchval("SELECT min(seq) FROM messages WHERE channel = $1 AND posted_at >= $2",
                                  self.id, since)
        return first or self.last_seq + 1

    async def move_place(self, db: asyncpg.Connection, who: Identity, place: int) -> None:
        await db.execute("UPDATE members SET place = $3 WHERE channel = $1 AND identity = $2 AND left_at IS NULL",
                         self.id, who.id, place)
