"""Read: a channel's messages from a pointer or a time onward (docs/capabilities/READ.md)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import asyncpg

from frontdesk.channel import Channel
from frontdesk.identity import Identity
from frontdesk.message import Message
from frontdesk.store import Refused

MOST = 200


@dataclass(frozen=True)
class Page:
    channel: str
    messages: list[Message]
    next: int
    more: bool
    closed: bool


async def read(db: asyncpg.Connection, reader: Identity, channel: str, *, start: int | None = None,
               since: datetime | None = None, limit: int = 50) -> Page:
    """Messages from ``start``, from ``since``, or from where the reader left off. A member's place moves to
    where this read starts: everything before it is now taken in. Someone reading as answerable for a member
    moves no place."""
    target = await Channel.get(db, channel)
    if not await target.readable_by(db, reader):
        raise Refused(f"you can't read {channel}")
    member = await target.member(db, reader)
    if since is not None:
        start = await target.start_at(db, since)
    elif start is None:
        start = member.place if member else 1
    # A pointer past the end would count messages not yet posted as taken in, so it stops at the end.
    start = max(1, min(start, target.last_seq + 1))
    limit = max(1, min(limit, MOST))
    messages = await Message.in_channel(db, channel, start, limit + 1)
    page = messages[:limit]
    if member is not None:
        await target.move_place(db, reader, start)
    return Page(channel=channel, messages=page, next=page[-1].seq + 1 if page else start,
                more=len(messages) > limit, closed=target.closed)
