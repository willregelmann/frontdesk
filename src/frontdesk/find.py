"""Find: identities, listed channels, and the finder's own channels (docs/capabilities/FIND.md)."""

from __future__ import annotations

from dataclasses import dataclass

import asyncpg

from frontdesk.channel import Channel, Standing
from frontdesk.identity import Identity


@dataclass(frozen=True)
class Listed:
    name: str
    kind: str
    answerable: str | None
    there: None = None   # the desk doesn't know who is there right now, so it never says


@dataclass(frozen=True)
class ChannelFound:
    id: str
    description: str
    listed: bool
    closed: bool
    owners: list[str]
    members: list[str]
    unread: int | None          # for a channel the finder is a member of
    reading_for: list[str]      # the agents whose channel the finder reads as answerable for them


@dataclass(frozen=True)
class Found:
    identities: list[Listed]
    listed_channels: list[ChannelFound]
    your_channels: list[ChannelFound]


async def find(db: asyncpg.Connection, finder: Identity, name: str | None = None) -> Found:
    """Everyone listed, or one name; the listed channels they are in; and the finder's own channels."""
    rows = await db.fetch(
        "SELECT i.name, i.kind, p.name AS answerable FROM identities i LEFT JOIN identities p ON p.id = i.answerable "
        "WHERE i.left_at IS NULL AND ($1::text IS NULL OR i.name = lower($1)) ORDER BY i.name", name)
    identities = [Listed(**dict(row)) for row in rows]
    channels = [(c, ChannelFound(**{field: getattr(c, field) for field in ChannelFound.__dataclass_fields__}))
                for c in await Channel.known_to(db, finder)]
    return Found(identities=identities,
                 listed_channels=[shown for c, shown in channels
                                  if c.joinable and (name is None or name.lower() in c.members)],
                 your_channels=[shown for c, shown in channels if c.standing is not Standing.OUTSIDER])
