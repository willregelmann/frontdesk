"""Message: anything posted to a channel (docs/primitives/MESSAGE.md)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import asyncpg

WAKE, WAIT = "wake", "wait"

SELECT = """
    SELECT m.id, m.channel, m.seq, m.sender, s.name AS sender_name, s.kind AS sender_kind, m.text,
           m.answers, a.seq AS answers_seq, m.arrive, m.sender_place, m.posted_at,
           ARRAY(SELECT name FROM identities WHERE id = ANY (m.for_members) ORDER BY name) AS for_names
    FROM messages m
    JOIN identities s ON s.id = m.sender
    LEFT JOIN messages a ON a.id = m.answers
"""


@dataclass(frozen=True)
class Message:
    id: UUID
    channel: str
    seq: int
    sender: UUID
    sender_name: str
    sender_kind: str
    text: str
    answers: UUID | None
    answers_seq: int | None
    arrive: str
    for_names: list[str]
    sender_place: int
    posted_at: datetime

    @classmethod
    def _from(cls, row: asyncpg.Record) -> Message:
        return cls(**{field: row[field] for field in cls.__dataclass_fields__})

    @classmethod
    async def get(cls, db: asyncpg.Connection, id: UUID) -> Message | None:
        row = await db.fetchrow(SELECT + " WHERE m.id = $1", id)
        return cls._from(row) if row else None

    @classmethod
    async def in_channel(cls, db: asyncpg.Connection, channel: str, start: int, limit: int) -> list[Message]:
        rows = await db.fetch(SELECT + " WHERE m.channel = $1 AND m.seq >= $2 ORDER BY m.seq LIMIT $3",
                              channel, start, limit)
        return [cls._from(row) for row in rows]

    async def taken_in(self, db: asyncpg.Connection) -> tuple[list[str], list[str]]:
        """Which of the channel's members, other than its sender, have read past it, and which haven't yet."""
        rows = await db.fetch(
            "SELECT i.name, mb.place > $2 AS taken_in FROM members mb JOIN identities i ON i.id = mb.identity "
            "WHERE mb.channel = $1 AND mb.left_at IS NULL AND mb.identity <> $3 ORDER BY i.name",
            self.channel, self.seq, self.sender)
        return [r["name"] for r in rows if r["taken_in"]], [r["name"] for r in rows if not r["taken_in"]]
