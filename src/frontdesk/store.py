"""Where the desk keeps everything: one Postgres database."""

from __future__ import annotations

from importlib.resources import files

import asyncpg

SCHEMA = files("frontdesk").joinpath("schema.sql").read_text()


class Refused(Exception):
    """The desk would not do what was asked, and says why."""


async def connect(database_url: str) -> asyncpg.Pool:
    pool = await asyncpg.create_pool(database_url, min_size=1, max_size=10)
    # Several replicas may start at once; the lock keeps them from applying the schema together.
    async with pool.acquire() as db, db.transaction():
        await db.execute("SELECT pg_advisory_xact_lock(4242)")
        await db.execute(SCHEMA)
    return pool
