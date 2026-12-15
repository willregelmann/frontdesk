"""Deliver: bring what arrives in a channel to a subscriber without being asked (docs/capabilities/DELIVER.md).

Deliver pages through a channel with the read that moves nobody's place, from the same pointers Read uses, so
delivery is never taken in and a subscriber can switch to reading, or back, with nothing skipped.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta

import anyio
import asyncpg
from anyio.abc import TaskStatus

from frontdesk.identity import Identity
from frontdesk.read import MOST, Page, fetch
from frontdesk.store import WAKES, Closed

log = logging.getLogger(__name__)

RETRY_SECONDS = 1


async def arrived(db: asyncpg.Connection, who: Identity, channel: str, pointer: int | None,
                  max_age: timedelta | None = None, limit: int = MOST) -> Page:
    """What has arrived from ``pointer`` on, or from now when it is None. Raises Closed once the channel is closed
    and there is nothing left in it to deliver."""
    page = await fetch(db, who, channel, pointer, max_age=max_age, limit=limit)
    if page.closed and not page.messages and not page.skipped:
        raise Closed(channel)
    return page


class Arrivals:
    """Wakes whoever is waiting on a topic: a channel, when anything about it changes, or an identity, when an
    approval to act as it is withdrawn. Postgres carries it, so a post on one replica wakes subscribers on every
    replica."""

    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool
        self._waiting: dict[str, set[anyio.Event]] = {}

    @asynccontextmanager
    async def running(self, _server=None) -> AsyncIterator[None]:
        async with anyio.create_task_group() as tasks:
            await tasks.start(self._listen)
            yield
            tasks.cancel_scope.cancel()

    async def _listen(self, *, task_status: TaskStatus[None]) -> None:
        """Listens for wakes, on a new connection whenever the one it has is lost."""
        started = False
        while True:
            try:
                async with self.pool.acquire() as listener:
                    lost = anyio.Event()

                    def ended(_connection) -> None:
                        lost.set()

                    listener.add_termination_listener(ended)
                    try:
                        await listener.add_listener(WAKES, self._arrived)
                        if started:
                            self._wake_everyone()   # whatever was sent with nobody listening is gone
                        else:
                            task_status.started()
                            started = True
                        await lost.wait()
                    finally:
                        # The pool takes back a connection that was lost, and refuses any more calls on it.
                        if not lost.is_set():
                            listener.remove_termination_listener(ended)
                            with anyio.CancelScope(shield=True):
                                await listener.remove_listener(WAKES, self._arrived)
                log.warning("the connection that listens for arrivals was lost: listening again")
            except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
                log.exception("can't listen for arrivals: trying again in %s s", RETRY_SECONDS)
                await anyio.sleep(RETRY_SECONDS)

    def _arrived(self, _connection, _pid, _name, topic: str) -> None:
        for event in self._waiting.get(topic, ()):
            event.set()

    def _wake_everyone(self) -> None:
        for events in self._waiting.values():
            for event in events:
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


async def follow(pool: asyncpg.Pool, arrivals: Arrivals, acting: Callable[[asyncpg.Connection], Awaitable[Identity]],
                 channel: str, pointer: int | None, max_age: timedelta | None, quiet: float) -> AsyncIterator[Page]:
    """What arrives in a channel from ``pointer`` on, a page at a time, for whoever ``acting`` says the subscriber
    acts as. It is asked again before every page. The first page comes at once, even with nothing in it. After that
    an empty page comes only after ``quiet`` seconds with nothing new. Ends by raising Refused, when they no longer act
    as anyone, can no longer read the channel, or have been given everything in one that is closed."""
    async with pool.acquire() as db:
        who = await acting(db)
    due = True
    while True:
        with arrivals.watch(channel, str(who.id)) as woken:
            async with pool.acquire() as db:
                page = await arrived(db, await acting(db), channel, pointer, max_age)
            if page.messages or page.skipped or due:
                yield page
            pointer, max_age, due = page.next, None, False
            if not page.more and not page.closed:
                with anyio.move_on_after(quiet) as waiting:
                    await woken.wait()
                due = waiting.cancelled_caught
