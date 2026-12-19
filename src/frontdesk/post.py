"""Post: leave a message in a channel, and keep a record of every attempt (docs/capabilities/POST.md)."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from uuid import UUID, uuid4

import asyncpg

from frontdesk.channel import Channel
from frontdesk.identity import Identity
from frontdesk.message import WAKE
from frontdesk.store import Refused


@dataclass(frozen=True)
class Posted:
    """What Post says: the message is in its channel, or is held, or why it is neither. Never that anyone has read it."""
    attempt: str
    state: str
    channel: str
    seq: int | None
    reason: str | None


async def post(db: asyncpg.Connection, sender: Identity, channel: str, text: str, *, answers: int | None = None,
               arrive: str = WAKE, for_members: list[str] | None = None, attempt: str | None = None,
               session: str | None = None) -> Posted:
    """Post a message. ``session`` is which of its sessions the sender says is posting. ``attempt`` is the sender's
    own name for this attempt: posting again under it returns the first outcome and never adds a second message."""
    async def leave(named: list[UUID], _attempt: str) -> UUID:
        return await Channel.append(db, sender, channel, text, answers=answers, arrive=arrive, for_members=named,
                                    session=session)
    return await recorded(db, sender, channel, for_members, attempt, "accepted", leave)


async def recorded(db: asyncpg.Connection, sender: Identity, channel: str, for_members: list[str] | None,
                   attempt: str | None, state: str, leave: Callable[[list[UUID], str], Awaitable[UUID | None]]) -> Posted:
    """Do what an attempt to post asks for, with a record of what came of it: ``state``, or refused. ``leave`` is given
    the members named and the attempt's name, and returns the message it added, if it did."""
    attempt = str(uuid4()) if attempt is None else attempt
    record = ("INSERT INTO attempts (sender, name_hash, channel, state, reason, message) "
              "VALUES ($1, $2, $3, $4, $5, $6)")
    try:
        async with db.transaction():
            named = await Identity.resolve(db, for_members or [])
            message = await leave([identity.id for identity in named], attempt)
            await db.execute(record, sender.id, hashed(attempt), channel, state, None, message)
    except asyncpg.UniqueViolationError:
        pass   # this attempt already has an outcome, and undoing this one leaves that as its record
    except Refused as refusal:
        await db.execute(record + " ON CONFLICT DO NOTHING", sender.id, hashed(attempt), _legible(channel), "refused",
                         _legible(str(refusal)), None)
    return await _record(db, sender, attempt)


def hashed(attempt: str) -> str:
    return hashlib.sha256(attempt.encode("utf-8", "surrogatepass")).hexdigest()


def _legible(text: str) -> str:
    """Text a sender gave, with what Postgres can't hold replaced, so that a refusal can always be recorded."""
    return text.encode("utf-8", "replace").decode().replace("\x00", "\ufffd")


async def _record(db: asyncpg.Connection, sender: Identity, attempt: str) -> Posted | None:
    row = await db.fetchrow(
        "SELECT a.state, a.channel, a.reason, m.seq FROM attempts a LEFT JOIN messages m ON m.id = a.message "
        "WHERE a.sender = $1 AND a.name_hash = $2", sender.id, hashed(attempt))
    return Posted(attempt=attempt, **dict(row)) if row else None


@dataclass(frozen=True)
class Became(Posted):
    """What became of an attempt: held, taken back, refused, or accepted and taken in by some members and not yet
    by others. Who has taken it in is None for a sender who can no longer read the channel."""
    taken_in_by: list[str] | None
    not_yet: list[str] | None


async def what_became(db: asyncpg.Connection, sender: Identity, attempt: str) -> Became:
    posted = await _record(db, sender, attempt)
    if posted is None:
        raise Refused(f"you have made no attempt to post named {attempt!r}")
    taken_in, not_yet = [], []
    if posted.state == "accepted":
        taken_in = not_yet = None
        with suppress(Refused):
            taken_in, not_yet = await Channel.taken_in(db, sender, posted.channel, posted.seq)
    return Became(**vars(posted), taken_in_by=taken_in, not_yet=not_yet)
