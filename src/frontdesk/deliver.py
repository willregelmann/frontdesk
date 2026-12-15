"""Deliver: bring what arrives in a channel to a subscriber without being asked (docs/capabilities/DELIVER.md).

Deliver pages through a channel with Read's own pointer and never moves anyone's place, so delivery is never
taken in and a subscriber can switch to reading, or back, with nothing skipped.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import anyio
import asyncpg

from frontdesk.channel import Channel
from frontdesk.identity import Identity
from frontdesk.read import MOST, Page, fetch
from frontdesk.store import WAKES


@dataclass(frozen=True)
class Start:
    at: int
    gap: bool   # messages before ``at`` that the subscriber asked to resume from were skipped


async def start(db: asyncpg.Connection, who: Identity, channel: str, pointer: int | None,
                max_age: timedelta | None = None) -> Start:
    """Where a subscription starts: at ``pointer``, or at the end when there is none. ``max_age`` moves the start
    up to the first message no older than that, and says so as a gap."""
    target = await Channel.readable(db, who, channel)
    if pointer is None:
        return Start(target.end, gap=False)
    at = target.within(pointer)
    if max_age is None:
        return Start(at, gap=False)
    floor = await target.first_since(db, datetime.now(UTC) - max_age)
    return Start(max(at, floor), gap=floor > at)


async def pending(db: asyncpg.Connection, who: Identity, channel: str, pointer: int, limit: int = MOST) -> Page:
    """What has arrived from ``pointer`` on, checked against who may read the channel every time."""
    return await fetch(db, who, channel, pointer, limit)


class Arrivals:
    """Wakes whoever is waiting on a topic: a channel, when a message is added to it, or an identity, when an
    approval to act as it is withdrawn. Postgres carries it, so a post on one replica wakes subscribers on every
    replica."""

    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool
        self._waiting: dict[str, set[anyio.Event]] = {}

    @asynccontextmanager
    async def running(self, _server=None) -> AsyncIterator[None]:
        async with self.pool.acquire() as listener:
            await listener.add_listener(WAKES, self._arrived)
            try:
                yield
            finally:
                await listener.remove_listener(WAKES, self._arrived)

    def _arrived(self, _connection, _pid, _name, topic: str) -> None:
        for event in self._waiting.get(topic, ()):
            event.set()

    @contextmanager
    def watch(self, *topics: str) -> Iterator[anyio.Event]:
        """An event set by the next wake for any of ``topics``. Watch before looking for what changed, so a change
        in between still sets it."""
        event = anyio.Event()
        for topic in topics:
            self._waiting.setdefault(topic, set()).add(event)
        try:
            yield event
        finally:
            for topic in topics:
                self._waiting[topic].discard(event)
                if not self._waiting[topic]:
                    del self._waiting[topic]


async def follow(pool: asyncpg.Pool, arrivals: Arrivals, who: Identity,
                 acting: Callable[[asyncpg.Connection], Awaitable[Identity]], channel: str, pointer: int,
                 quiet: float) -> AsyncIterator[Page]:
    """Pages of a channel from ``pointer`` on, as messages arrive, for ``who``. A page with no messages comes after
    ``quiet`` seconds with nothing new. ``acting`` says who the subscriber acts as, and is asked again before every
    page. Ends by raising Refused once they no longer act as anyone, or can no longer read the channel."""
    went_quiet = False
    while True:
        with arrivals.watch(channel, str(who.id)) as woken:
            async with pool.acquire() as db:
                page = await pending(db, await acting(db), channel, pointer)
            if page.messages or went_quiet:
                yield page
            pointer, went_quiet = page.next, False
            if not page.more:
                with anyio.move_on_after(quiet) as waiting:
                    await woken.wait()
                went_quiet = waiting.cancelled_caught
