"""Find: identities, listed channels, the finder's own channels and what is waiting in them
(docs/capabilities/FIND.md)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import asyncpg

from frontdesk.channel import Channel, Standing
from frontdesk.identity import Identity
from frontdesk.message import Envelope
from frontdesk.read import MOST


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
    carried_by: str | None      # the connector that carries it to and from a chat elsewhere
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


async def find(db: asyncpg.Connection, finder: Identity, name: str | None = None,
               session: str | None = None) -> Found:
    """Everyone listed, or one name; the listed channels they are in; and the finder's own channels."""
    rows = await db.fetch(
        "SELECT i.name, i.kind, p.name AS answerable FROM identities i LEFT JOIN identities p ON p.id = i.answerable "
        "WHERE i.left_at IS NULL ORDER BY i.name")
    identities = [Listed(**dict(row)) for row in rows if name is None or row["name"] == name.lower()]
    channels = [(c, ChannelFound(**{field: getattr(c, field) for field in ChannelFound.__dataclass_fields__}))
                for c in await Channel.known_to(db, finder, session)]
    return Found(identities=identities,
                 listed_channels=[shown for c, shown in channels
                                  if c.joinable and (name is None or name.lower() in c.members)],
                 your_channels=[shown for c, shown in channels if c.standing is not Standing.OUTSIDER])


@dataclass(frozen=True)
class Waiting:
    messages: list[Envelope]   # newest first
    more: bool                 # older ones are waiting too


async def waiting(db: asyncpg.Connection, finder: Identity, *, session: str | None = None,
                  places: Mapping[str, int] | None = None, limit: int = 50) -> Waiting:
    """What the finder hasn't taken in, across every channel they are a member of. A ``session`` that keeps its own
    places gives them, by channel."""
    limit = max(1, min(limit, MOST))
    found = await Channel.waiting_for(db, finder, session, places or {}, limit + 1)
    return Waiting(messages=found[:limit], more=len(found) > limit)
