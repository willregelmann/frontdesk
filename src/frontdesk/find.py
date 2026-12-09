"""Find: identities, listed channels, and the finder's own channels (docs/capabilities/FIND.md)."""

from __future__ import annotations

from dataclasses import dataclass

import asyncpg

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
    unread: int | None = None          # for the finder's own channels
    reading_for: str | None = None     # the agent whose channel the finder reads as answerable for it


@dataclass(frozen=True)
class Found:
    identities: list[Listed]
    listed_channels: list[ChannelFound]
    your_channels: list[ChannelFound]


_CHANNEL = """
    SELECT c.id, c.description, c.listed, c.closed_at IS NOT NULL AS closed,
           ARRAY(SELECT i.name FROM members m JOIN identities i ON i.id = m.identity
                 WHERE m.channel = c.id AND m.left_at IS NULL AND m.owner ORDER BY i.name) AS owners,
           ARRAY(SELECT i.name FROM members m JOIN identities i ON i.id = m.identity
                 WHERE m.channel = c.id AND m.left_at IS NULL ORDER BY i.name) AS members
    FROM channels c
"""


async def find(db: asyncpg.Connection, finder: Identity, name: str | None = None) -> Found:
    """Everyone listed, or one name; the listed channels they are in; and the finder's own channels."""
    rows = await db.fetch(
        "SELECT i.name, i.kind, p.name AS answerable FROM identities i LEFT JOIN identities p ON p.id = i.answerable "
        "WHERE i.left_at IS NULL AND ($1::text IS NULL OR i.name = lower($1)) ORDER BY i.name", name)
    identities = [Listed(**dict(row)) for row in rows]
    listed = await db.fetch(
        _CHANNEL + " WHERE c.listed AND c.closed_at IS NULL AND ($1::text IS NULL OR EXISTS ("
        "SELECT 1 FROM members m JOIN identities i ON i.id = m.identity "
        "WHERE m.channel = c.id AND m.left_at IS NULL AND i.name = lower($1))) ORDER BY c.id", name)
    own = await db.fetch(
        "SELECT ch.*, (SELECT count(*) FROM messages msg WHERE msg.channel = ch.id AND msg.seq >= me.place "
        "AND msg.sender <> $1) AS unread FROM (" + _CHANNEL + ") ch "
        "JOIN members me ON me.channel = ch.id AND me.identity = $1 AND me.left_at IS NULL ORDER BY ch.id",
        finder.id)
    watched = await db.fetch(
        "SELECT DISTINCT ON (ch.id) ch.*, a.name AS reading_for FROM (" + _CHANNEL + ") ch "
        "JOIN members m ON m.channel = ch.id AND m.left_at IS NULL "
        "JOIN identities a ON a.id = m.identity AND a.answerable = $1 "
        "WHERE NOT EXISTS (SELECT 1 FROM members me WHERE me.channel = ch.id AND me.identity = $1 "
        "AND me.left_at IS NULL) ORDER BY ch.id, a.name", finder.id)
    return Found(identities=identities, listed_channels=[ChannelFound(**dict(row)) for row in listed],
                 your_channels=[ChannelFound(**dict(row)) for row in [*own, *watched]])
