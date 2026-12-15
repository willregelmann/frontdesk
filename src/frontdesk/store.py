"""Where the desk keeps everything: one Postgres database."""

from __future__ import annotations

from importlib.resources import files

import asyncpg

SCHEMA = files("frontdesk").joinpath("schema.sql").read_text()


class Refused(Exception):
    """The desk would not do what was asked, and says why."""


class NoChannel(Refused):
    """There is no such channel, or none that whoever asked may know of. Both get this one answer."""

    def __init__(self, channel: str):
        super().__init__(f"no channel {channel!r}")


class Closed(Refused):
    """The channel is closed: nothing more is added to it."""

    def __init__(self, channel: str):
        super().__init__(f"channel {channel} is closed")


def storable(text: str) -> bool:
    """Whether Postgres can hold this text: it takes neither NUL nor a lone surrogate, and JSON can carry both."""
    return "\x00" not in text and not any("\ud800" <= c <= "\udfff" for c in text)


WAKES = "arrivals"


async def wake(db: asyncpg.Connection, topic: str) -> None:
    """Wake whatever is waiting on ``topic``, on every replica. Postgres sends it when the transaction commits, so
    nothing is woken for a change that was never made."""
    await db.execute("SELECT pg_notify($1, $2)", WAKES, topic)


async def connect(database_url: str) -> asyncpg.Pool:
    pool = await asyncpg.create_pool(database_url, min_size=1, max_size=10)
    # Several replicas may start at once; the lock keeps them from applying the schema together.
    async with pool.acquire() as db, db.transaction():
        await db.execute("SELECT pg_advisory_xact_lock(4242)")
        await db.execute(SCHEMA)
    return pool
