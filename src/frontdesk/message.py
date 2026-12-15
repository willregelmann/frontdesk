"""Message: anything posted to a channel (docs/primitives/MESSAGE.md)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import asyncpg

from frontdesk.store import Refused, storable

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

    @staticmethod
    async def add(db: asyncpg.Connection, channel: str, seq: int, sender: UUID, text: str, *, answers: int | None,
                  arrive: str, for_members: list[UUID], sender_place: int) -> UUID:
        """Add a message at its place in a channel. Only the channel knows what that place is."""
        if arrive not in (WAKE, WAIT):
            raise Refused("arrive is 'wake' or 'wait'")
        if not text.strip():
            raise Refused("a message needs some text")
        if not storable(text):
            raise Refused("a message's text can't contain NUL or half of a surrogate pair")
        return await db.fetchval(
            "INSERT INTO messages (id, channel, seq, sender, text, answers, arrive, for_members, sender_place) "
            "VALUES (gen_random_uuid(), $1, $2, $3, $4, (SELECT id FROM messages WHERE channel = $1 AND seq = $5), "
            "$6, $7, $8) RETURNING id", channel, seq, sender, text, answers, arrive, for_members, sender_place)

    @classmethod
    async def in_channel(cls, db: asyncpg.Connection, channel: str, start: int, limit: int) -> list[Message]:
        rows = await db.fetch(SELECT + " WHERE m.channel = $1 AND m.seq >= $2 ORDER BY m.seq LIMIT $3",
                              channel, start, limit)
        return [cls._from(row) for row in rows]
