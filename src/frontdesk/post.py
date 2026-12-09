"""Post: leave a message in a channel, and keep a record of every attempt (docs/capabilities/POST.md)."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

import asyncpg

from frontdesk.channel import Channel
from frontdesk.identity import Identity
from frontdesk.message import WAIT, WAKE, Message
from frontdesk.store import Refused


@dataclass(frozen=True)
class Posted:
    """What Post says: the message is in its channel, or why it isn't. Never that anyone has read it."""
    id: UUID
    state: str
    channel: str | None
    seq: int | None = None
    reason: str | None = None


async def post(db: asyncpg.Connection, sender: Identity, channel: str, text: str, *, answers: int | None = None,
               arrive: str = WAKE, for_members: list[str] | None = None, id: UUID | None = None) -> Posted:
    """Post a message. Posting again with the same ``id`` never adds a second message."""
    id = id or uuid4()
    earlier = await _record(db, sender, id)
    if earlier is not None:
        return earlier
    try:
        if arrive not in (WAKE, WAIT):
            raise Refused("arrive is 'wake' or 'wait'")
        if not text.strip():
            raise Refused("a message needs some text")
        async with db.transaction():
            target = await Channel.get(db, channel, lock=True)
            named = await Identity.resolve(db, for_members or [])
            message = await target.append(db, sender, id, text, answers=answers, arrive=arrive, for_members=named)
            await db.execute("INSERT INTO posts (id, sender, channel, state) VALUES ($1, $2, $3, 'accepted')",
                             id, sender.id, channel)
        return Posted(id=id, state="accepted", channel=channel, seq=message.seq)
    except asyncpg.UniqueViolationError:
        # Either the same post arrived twice at once and the other attempt recorded it, or the id is someone else's.
        return await _record(db, sender, id) or Posted(id=id, state="refused", channel=channel,
                                                        reason="that id is already in use")
    except Refused as refusal:
        await db.execute(
            "INSERT INTO posts (id, sender, channel, state, reason) VALUES ($1, $2, $3, 'refused', $4) "
            "ON CONFLICT (id) DO NOTHING", id, sender.id, channel, str(refusal))
        return Posted(id=id, state="refused", channel=channel, reason=str(refusal))


async def _record(db: asyncpg.Connection, sender: Identity, id: UUID) -> Posted | None:
    row = await db.fetchrow(
        "SELECT p.sender, p.state, p.channel, p.reason, m.seq FROM posts p LEFT JOIN messages m ON m.id = p.id "
        "WHERE p.id = $1", id)
    if row is None or row["sender"] != sender.id:
        return None
    return Posted(id=id, state=row["state"], channel=row["channel"], seq=row["seq"], reason=row["reason"])


@dataclass(frozen=True)
class Became:
    """What became of a post: refused, or accepted and taken in by some members and not yet by others."""
    id: UUID
    state: str
    channel: str | None
    seq: int | None
    reason: str | None
    taken_in_by: list[str]
    not_yet: list[str]


async def what_became(db: asyncpg.Connection, sender: Identity, id: UUID) -> Became:
    record = await _record(db, sender, id)
    if record is None:
        raise Refused(f"you have posted nothing with id {id}")
    taken_in, not_yet = [], []
    if record.state == "accepted":
        taken_in, not_yet = await (await Message.get(db, id)).taken_in(db)
    return Became(id=id, state=record.state, channel=record.channel, seq=record.seq, reason=record.reason,
                  taken_in_by=taken_in, not_yet=not_yet)
