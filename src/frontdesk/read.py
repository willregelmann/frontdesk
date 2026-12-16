"""Read: a channel's messages from a pointer or a time onward (docs/capabilities/READ.md)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import asyncpg

from frontdesk.channel import Channel
from frontdesk.identity import Identity
from frontdesk.message import Message

MOST = 200


@dataclass(frozen=True)
class Page:
    channel: str
    messages: list[Message]
    start: int
    next: int
    more: bool
    closed: bool
    skipped: bool = False   # messages from the pointer asked for up to ``start`` were left out


async def fetch(db: asyncpg.Connection, reader: Identity, channel: str, start: int | None, *,
                max_age: timedelta | None = None, limit: int = MOST) -> Page:
    """Messages from ``start``, or from the end when it is None, moving nobody's place. ``max_age`` skips ahead to
    the first message no older than that, and the page says so."""
    target = await Channel.readable(db, reader, channel)
    if start is None:
        return await _page(db, target, target.end, limit)
    if max_age is None:
        return await _page(db, target, start, limit)
    recent = await target.first_since(db, datetime.now(UTC) - max_age)
    page = await _page(db, target, max(start, recent), limit)
    return replace(page, skipped=page.start > target.within(start))


async def _page(db: asyncpg.Connection, target: Channel, start: int, limit: int) -> Page:
    start = target.within(start)
    limit = max(1, min(limit, MOST))
    messages = await Message.in_channel(db, target.id, start, limit + 1)
    page = messages[:limit]
    return Page(channel=target.id, messages=page, start=start, next=page[-1].seq + 1 if page else start,
                more=len(messages) > limit, closed=target.closed)


async def read(db: asyncpg.Connection, reader: Identity, channel: str, *, start: int | None = None,
               since: datetime | None = None, limit: int = 50, keep_place: bool = False) -> Page:
    """Messages from ``start``, from ``since``, or from where the reader left off. A member's place moves to
    where this read starts: everything before it is now taken in. With ``keep_place`` it stays where it is. Someone
    reading as answerable for a member moves no place."""
    target = await Channel.readable(db, reader, channel)
    if since is not None:
        start = await target.first_since(db, since)
    elif start is None:
        start = target.place or 1
    page = await _page(db, target, start, limit)
    if not keep_place:
        await Channel.move_place(db, reader, channel, page.start)
    return page
