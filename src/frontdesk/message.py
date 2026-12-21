"""Message: anything posted to a channel (docs/primitives/MESSAGE.md)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Self
from uuid import UUID

import asyncpg

from frontdesk.store import Refused, storable

WAKE, WAIT = "wake", "wait"

LONGEST_SESSION = 200

# An envelope's fields, from a message m and its sender s.
ENVELOPE = """
    m.channel, m.seq, m.sender, s.name AS sender_name, s.kind AS sender_kind, m.session, m.arrive, m.posted_at,
    m.held_until, (SELECT carried_by FROM channels WHERE id = m.channel) AS carried_by,
    (SELECT seq FROM messages WHERE id = m.answers) AS answers_seq,
    ARRAY(SELECT name FROM identities WHERE id = ANY (m.for_members) ORDER BY name) AS for_names
"""

SELECT = f"""
    SELECT {ENVELOPE}, m.id, m.text, m.answers, m.sender_place
    FROM messages m
    JOIN identities s ON s.id = m.sender
"""


def named_session(session: str | None) -> str | None:
    """The label a session goes by, if it can be one. It is the caller's own word, and means nothing to the desk."""
    if session is not None and not (0 < len(session) <= LONGEST_SESSION and storable(session)):
        raise Refused(f"a session is 1 to {LONGEST_SESSION} characters, without NUL or half of a surrogate pair")
    return session


@dataclass(frozen=True)
class Envelope:
    """Everything about a message but what it says."""
    channel: str
    seq: int
    sender: UUID
    sender_name: str
    sender_kind: str
    session: str | None   # which of its sessions the sender says this is from
    arrive: str
    for_names: list[str]
    posted_at: datetime
    held_until: datetime | None   # for one that was held
    answers_seq: int | None
    carried_by: str | None        # the connector that carries its channel to and from a chat elsewhere

    @classmethod
    def from_row(cls, row: asyncpg.Record) -> Self:
        return cls(**{field: row[field] for field in cls.__dataclass_fields__})


@dataclass(frozen=True)
class Message(Envelope):
    id: UUID
    text: str
    answers: UUID | None
    sender_place: int

    @staticmethod
    def check(text: str, arrive: str, session: str | None) -> None:
        """Refuse what no message may say."""
        if arrive not in (WAKE, WAIT):
            raise Refused("arrive is 'wake' or 'wait'")
        if not text.strip():
            raise Refused("a message needs some text")
        if not storable(text):
            raise Refused("a message's text can't contain NUL or half of a surrogate pair")
        named_session(session)

    @classmethod
    async def add(cls, db: asyncpg.Connection, channel: str, seq: int, sender: UUID, text: str, *, answers: int | None,
                  arrive: str, for_members: list[UUID], sender_place: int, session: str | None,
                  held_until: datetime | None) -> UUID:
        """Add a message at its place in a channel. Only the channel knows what that place is."""
        cls.check(text, arrive, session)
        return await db.fetchval(
            "INSERT INTO messages (id, channel, seq, sender, text, answers, arrive, for_members, sender_place, session, "
            "held_until) VALUES (gen_random_uuid(), $1, $2, $3, $4, (SELECT id FROM messages WHERE channel = $1 AND seq = $5), "
            "$6, $7, $8, $9, $10) RETURNING id", channel, seq, sender, text, answers, arrive, for_members, sender_place,
            session, held_until)

    @classmethod
    async def in_channel(cls, db: asyncpg.Connection, channel: str, start: int, limit: int) -> list[Message]:
        rows = await db.fetch(SELECT + " WHERE m.channel = $1 AND m.seq >= $2 ORDER BY m.seq LIMIT $3",
                              channel, start, limit)
        return [cls.from_row(row) for row in rows]
