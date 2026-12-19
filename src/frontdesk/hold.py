"""Hold: a message that appears in its channel only at a set time (docs/capabilities/HOLD.md)."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import anyio
import asyncpg

from frontdesk.channel import Channel
from frontdesk.deliver import RETRY_SECONDS, Arrivals
from frontdesk.identity import Identity
from frontdesk.message import WAKE, Message
from frontdesk.post import Posted, hashed, recorded, what_became
from frontdesk.store import Refused, wake

log = logging.getLogger(__name__)

HELD = "held"          # the topic woken when something more is held
LONGEST_WAIT = 60      # seconds: the clock that waiting goes by stops while a laptop sleeps, and the time of day doesn't


@dataclass(frozen=True)
class Held:
    attempt: str
    channel: str
    text: str
    until: datetime


async def hold(db: asyncpg.Connection, sender: Identity, channel: str, text: str, until: datetime, *,
               answers: int | None = None, arrive: str = WAKE, for_members: list[str] | None = None,
               attempt: str | None = None, session: str | None = None) -> Posted:
    """Post a message that appears at ``until``. The rest is as for ``post``, and what it would refuse is refused now."""
    async def leave(named: list[UUID], attempt: str) -> None:
        Message.check(text, arrive, session)
        seen = await Channel.seen_by(db, sender, channel)
        await seen.refuse_post(db, answers=answers, for_members=named)
        await db.execute(
            "INSERT INTO held (sender, name_hash, attempt, channel, text, answers, arrive, for_members, sender_place, "
            "session, until) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)", sender.id, hashed(attempt),
            json.dumps(attempt), channel, text, answers, arrive, named, seen.place, session, until)
        await wake(db, HELD)
    return await recorded(db, sender, channel, for_members, attempt, "held", leave)


async def held(db: asyncpg.Connection, sender: Identity) -> list[Held]:
    """What the sender is holding, the next to appear first."""
    rows = await db.fetch("SELECT attempt, channel, text, until FROM held WHERE sender = $1 ORDER BY until", sender.id)
    return [Held(**{**row, "attempt": json.loads(row["attempt"])}) for row in rows]


async def take_back(db: asyncpg.Connection, sender: Identity, attempt: str) -> None:
    async with db.transaction():
        taken = await db.fetchval("DELETE FROM held WHERE sender = $1 AND name_hash = $2 RETURNING true", sender.id,
                                  hashed(attempt))
        if taken:
            await _came_to(db, sender.id, hashed(attempt), "taken back")
            return
    raise Refused(f"{attempt!r} isn't held: it was {(await what_became(db, sender, attempt)).state}")


async def _came_to(db: asyncpg.Connection, sender: UUID, name_hash: str, state: str, *, reason: str | None = None,
                   message: UUID | None = None) -> None:
    await db.execute("UPDATE attempts SET state = $3, reason = $4, message = $5 WHERE sender = $1 AND name_hash = $2",
                     sender, name_hash, state, reason, message)


async def appear(db: asyncpg.Connection) -> bool:
    """Put the next held message whose time has come in its channel. False when there is none."""
    async with db.transaction():
        due = await db.fetchrow(
            "DELETE FROM held WHERE (sender, name_hash) = (SELECT sender, name_hash FROM held WHERE until <= now() "
            "ORDER BY until LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *")
        if due is None:
            return False
        whose = due["sender"], due["name_hash"]
        try:
            async with db.transaction():
                sender = await Identity.get(db, due["sender"])
                if sender is None:
                    raise Refused("its sender has left the desk")
                message = await Channel.append(
                    db, sender, due["channel"], due["text"], answers=due["answers"],
                    arrive=due["arrive"], for_members=due["for_members"], session=due["session"],
                    sender_place=due["sender_place"], held_until=due["until"])
            await _came_to(db, *whose, "accepted", message=message)
        except Refused as refusal:
            await _came_to(db, *whose, "refused", reason=str(refusal))
    return True


@asynccontextmanager
async def running(pool: asyncpg.Pool, arrivals: Arrivals) -> AsyncIterator[None]:
    """Held messages appear at their times for as long as this is open."""
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(_keep_time, pool, arrivals)
        yield
        tasks.cancel_scope.cancel()


async def _keep_time(pool: asyncpg.Pool, arrivals: Arrivals) -> None:
    while True:
        try:
            with arrivals.watch(HELD) as more:
                async with pool.acquire() as db:
                    while await appear(db):
                        pass
                    left = await db.fetchval("SELECT extract(epoch FROM min(until) - clock_timestamp())::float FROM held")
                with anyio.move_on_after(LONGEST_WAIT if left is None else max(0, min(left, LONGEST_WAIT))):
                    await more.wait()
        except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
            log.exception("held messages can't appear: trying again in %s s", RETRY_SECONDS)
            await anyio.sleep(RETRY_SECONDS)
