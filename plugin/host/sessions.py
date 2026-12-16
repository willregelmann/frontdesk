"""What the agent keeps about its own sessions on this machine: the channels each one follows, and how far each has
read in them. One database in the plugin's data directory, shared by every process of every session.

Each session has its own channel, and follows it for good. Any other channel is followed by the session that last
opened it, joined it or posted in it. A message goes to the session that follows its channel while that session is
listening, and otherwise to the main conversation.
"""

from __future__ import annotations

import fcntl
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent (name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    process INTEGER UNIQUE,               -- the Claude Code process it runs in
    main INTEGER NOT NULL,                -- whether it was started as the agent's main conversation
    began REAL NOT NULL,
    channel TEXT UNIQUE,                  -- its own
    turn TEXT,                            -- the last to begin in it
    finished INTEGER NOT NULL DEFAULT 0,  -- how many of its turns have
    entered REAL,                         -- when it last wrote in its journal
    entered_after INTEGER NOT NULL DEFAULT 0   -- how many had finished by then
);
CREATE TABLE IF NOT EXISTS followed (     -- channels that are no session's own
    channel TEXT PRIMARY KEY, session TEXT NOT NULL, used REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS places (       -- the next message a session hasn't taken in, by channel
    session TEXT NOT NULL, channel TEXT NOT NULL, place INTEGER NOT NULL,
    told INTEGER NOT NULL DEFAULT 0,      -- the place the desk was last given
    PRIMARY KEY (session, channel)
);
CREATE TABLE IF NOT EXISTS shown (        -- the place each will have once the turn in progress has finished
    session TEXT NOT NULL, channel TEXT NOT NULL, next INTEGER NOT NULL, PRIMARY KEY (session, channel)
);
"""


@dataclass(frozen=True)
class Session:
    id: str          # what it is called in Claude Code, and the label it posts under
    main: bool
    channel: str | None
    finished: int    # how many of its turns have
    unentered: int   # how many of those since it last wrote in its journal


class Sessions:
    def __init__(self, data: Path) -> None:
        self._listening = data / "listening"
        self._listening.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(data / "sessions.db", timeout=10, isolation_level=None, check_same_thread=False)
        self._alone = threading.RLock()
        with self._changing():
            for statement in _SCHEMA.split(";\n"):
                self._db.execute(statement)

    @contextmanager
    def _changing(self) -> Iterator[None]:
        with self._alone:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _rows(self, query: str, *values: object) -> list[tuple]:
        with self._alone:
            return self._db.execute(query, values).fetchall()

    # -- the agent ------------------------------------------------------------------------------------

    @property
    def agent(self) -> str | None:
        """The agent's name at the desk, once the desk has said it."""
        return next((name for [name] in self._rows("SELECT name FROM agent")), None)

    def belong_to(self, name: str) -> None:
        """These are the sessions of the agent the desk calls ``name``. Another agent's channels and places mean
        nothing to it, so they go."""
        if name == self.agent:
            return
        with self._changing():
            for table in ("agent", "followed", "places", "shown"):
                self._db.execute(f"DELETE FROM {table}")
            self._db.execute("UPDATE sessions SET channel = NULL, entered = NULL, entered_after = finished")
            self._db.execute("INSERT INTO agent VALUES (?)", (name,))

    # -- sessions -------------------------------------------------------------------------------------

    def began(self, id: str, process: int, main: bool) -> Session:
        """A session is running in ``process``. One that was in the middle of a turn in another process died there, so
        what that turn was shown was never taken in."""
        with self._changing():
            self._db.execute("DELETE FROM shown WHERE session = ? AND NOT EXISTS ("
                             "SELECT 1 FROM sessions WHERE id = session AND process = ?)", (id, process))
            self._db.execute("UPDATE sessions SET process = NULL WHERE process = ?", (process,))
            self._db.execute("INSERT INTO sessions (id, process, main, began) VALUES (?, ?, ?, ?) ON CONFLICT (id) "
                             "DO UPDATE SET process = excluded.process, main = excluded.main",
                             (id, process, main, time.time()))
        return self._one("id = ?", id)

    def ended(self, id: str) -> None:
        with self._changing():
            self._db.execute("UPDATE sessions SET process = NULL WHERE id = ?", (id,))

    def running_in(self, process: int) -> Session | None:
        """The session a Claude Code process is running now. It changes during the process's life, as with /clear."""
        return self._one("process = ?", process)

    def _one(self, where: str, *values: object) -> Session | None:
        found = self._rows("SELECT id, main, channel, finished, finished - entered_after FROM sessions "
                           f"WHERE {where}", *values)
        return next((Session(id, bool(main), *rest) for id, main, *rest in found), None)

    @contextmanager
    def listening_for(self, id: str) -> Iterator[bool]:
        """Hold that session ``id`` is listening, until the block or this process ends. False when another process
        already does."""
        with self._listening.joinpath(id).open("a") as held:
            yield _lock(held, fcntl.LOCK_EX)

    def _is_listening(self, id: str) -> bool:
        if not self._rows("SELECT 1 FROM sessions WHERE id = ? AND process IS NOT NULL", id):
            return False    # it has ended, though what listened for it may not have noticed yet
        try:
            with self._listening.joinpath(id).open() as held:
                return not _lock(held, fcntl.LOCK_SH)
        except FileNotFoundError:
            return False

    @property
    def _main(self) -> str | None:
        """The main conversation: of the sessions listening, the one that began first. Once any session has been
        started as the main conversation, only one that was can be it."""
        running = self._rows("SELECT id FROM sessions WHERE process IS NOT NULL "
                             "AND main = (SELECT max(main) FROM sessions) ORDER BY began")
        return next((id for [id] in running if self._is_listening(id)), None)

    # -- channels -------------------------------------------------------------------------------------

    def own(self, id: str, channel: str) -> None:
        """Give a session the channel just opened for it."""
        with self._changing():
            self._db.execute("UPDATE sessions SET channel = ? WHERE id = ?", (channel, id))
            self._db.execute("INSERT INTO places (session, channel, place) VALUES (?, ?, 1)", (id, channel))

    def use(self, id: str, channel: str, place: int | None = None) -> None:
        """A session opened a channel, joined it or posted in it, and so follows it unless it is a session's own. Its
        ``place`` there is the one the desk keeps, when it isn't given."""
        with self._changing():
            follower = self._follower(channel)
            if self._one("channel = ?", channel):
                return
            self._db.execute("INSERT OR REPLACE INTO followed VALUES (?, ?, ?)", (channel, id, time.time()))
            if follower != id:
                self._db.execute("DELETE FROM places WHERE channel = ?", (channel,))
            if place is not None:
                self._db.execute("INSERT OR IGNORE INTO places (session, channel, place) VALUES (?, ?, ?)",
                                 (id, channel, place))

    def drop(self, channel: str) -> None:
        """Nothing more will come from this channel."""
        with self._changing():
            self._db.execute("UPDATE sessions SET channel = NULL WHERE channel = ?", (channel,))
            for table in ("followed", "places", "shown"):
                self._db.execute(f"DELETE FROM {table} WHERE channel = ?", (channel,))

    def _follower(self, channel: str) -> str | None:
        return next((id for [id] in self._rows(
            "SELECT id FROM sessions WHERE channel = ?1 UNION ALL SELECT session FROM followed WHERE channel = ?1",
            channel)), None)

    def goes_to(self, id: str, channel: str) -> bool:
        """Whether a message in this channel is for session ``id`` to be shown."""
        follower = self._follower(channel)
        return follower == id or (self._main == id and not (follower and self._is_listening(follower)))

    def going_to(self, id: str, most: int) -> list[str]:
        """The channels a session is to be shown messages from, of those any session follows: its own, then the
        ``most`` recently used."""
        channels = self._rows("SELECT channel FROM sessions WHERE id = ?1 AND channel IS NOT NULL UNION ALL "
                              "SELECT channel FROM (SELECT channel, used FROM followed UNION ALL "
                              "SELECT channel, began FROM sessions WHERE id <> ?1 AND channel IS NOT NULL "
                              "ORDER BY used DESC)", id)
        mine = (channel for [channel] in channels if self.goes_to(id, channel))
        return [channel for channel, _ in zip(mine, range(most), strict=False)]

    # -- how far each has read ------------------------------------------------------------------------

    def places(self, id: str) -> dict[str, int]:
        return dict(self._rows("SELECT channel, place FROM places WHERE session = ?", id))

    def reached(self, id: str, channel: str) -> int | None:
        """The next message a session hasn't been given, in the turn in progress or before. None when only the desk
        knows."""
        return next((n for [n] in self._rows(
            "SELECT next FROM shown WHERE session = ?1 AND channel = ?2 UNION ALL "
            "SELECT place FROM places WHERE session = ?1 AND channel = ?2", id, channel)), None)

    def turn_began(self, id: str, turn: str) -> bool:
        """Whatever an earlier turn was shown and didn't finish with is shown again. False when ``turn`` had begun
        already."""
        with self._changing():
            began = self._db.execute("UPDATE sessions SET turn = ?2 WHERE id = ?1 AND turn IS NOT ?2", (id, turn)).rowcount
            if began:
                self._db.execute("DELETE FROM shown WHERE session = ?", (id,))
        return bool(began)

    def was_shown(self, id: str, channel: str, next: int) -> None:
        """The turn in progress was given everything in a channel before ``next``."""
        with self._changing():
            self._db.execute("INSERT INTO shown VALUES (?, ?, ?) ON CONFLICT (session, channel) "
                             "DO UPDATE SET next = max(next, excluded.next)", (id, channel, next))

    def turn_finished(self, id: str) -> None:
        """What the turn was shown is taken in."""
        with self._changing():
            self._db.execute("INSERT INTO places (session, channel, place) SELECT session, channel, next FROM shown "
                             "WHERE session = ? ON CONFLICT (session, channel) "
                             "DO UPDATE SET place = max(place, excluded.place)", (id,))
            self._db.execute("DELETE FROM shown WHERE session = ?", (id,))
            self._db.execute("UPDATE sessions SET finished = finished + 1 WHERE id = ?", (id,))

    def untold(self, id: str) -> list[tuple[str, int]]:
        """The places the desk hasn't been given yet, in the channels that go to this session."""
        return [(channel, place) for channel, place in self._rows(
            "SELECT channel, place FROM places WHERE session = ? AND place > max(told, 1)", id)
            if self.goes_to(id, channel)]

    def told(self, id: str, channel: str, place: int) -> None:
        """The desk has a session's place. In a channel another session follows, that is the only place to keep."""
        with self._changing():
            self._db.execute("UPDATE places SET told = ? WHERE session = ? AND channel = ?", (place, id, channel))
            if self._follower(channel) != id:
                self._db.execute("DELETE FROM places WHERE session = ? AND channel = ?", (id, channel))

    # -- journals -------------------------------------------------------------------------------------

    def entered(self, id: str) -> None:
        """A session wrote in its journal."""
        with self._changing():
            self._db.execute("UPDATE sessions SET entered = ?, entered_after = finished WHERE id = ?", (time.time(), id))

    def journals(self, since: float) -> list[tuple[str, str]]:
        """Each session with an entry since then and its channel, the latest first."""
        return self._rows("SELECT id, channel FROM sessions WHERE entered >= ? AND channel IS NOT NULL "
                          "ORDER BY entered DESC", since)


def _lock(file: IO, how: int) -> bool:
    try:
        fcntl.flock(file, how | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
