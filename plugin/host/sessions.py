"""What the agent keeps about its own sessions on this machine. One database in the plugin's data directory, shared by
every process of every session.

- A session is open while a message can start a turn in it, or a turn is in progress in it.
- Each session has its own channel. Any other channel is followed by the session that last opened it, joined it or
  posted in it.
- A message that answers one a session posted is for that session while it is open. Any other is for the session its
  channel belongs to or is followed by, while that one is open, and otherwise for the main conversation.
- The main conversation is the open session that is named as it. When none is, it is the one open longest of those a
  message can start a turn in.
- A message is taken in by the one session it is for. The desk keeps one place in a channel for the whole agent, and it
  moves past what nobody is still to take in. What has been taken in ahead of it is kept here.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from host.running import LISTENER, TOOLS, Running

KEPT = 90 * 24 * 3600                       # seconds a session is remembered after its last turn began
RETRY_FIRST, RETRY_LONGEST = 10, 30 * 60    # seconds before messages ring again after failed turns: doubling, and the most

STARTING = 20                               # seconds a session's listener has to start in, when it has one

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent (name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    process INTEGER UNIQUE,               -- the Claude Code process it runs in, until it is known to have ended
    main INTEGER NOT NULL,                -- whether it is named as the agent's main conversation
    began REAL NOT NULL,                  -- when that process began to run it
    used REAL NOT NULL,                   -- when its last turn began
    channel TEXT UNIQUE,                  -- its own
    turn TEXT,                            -- the last to begin in it
    in_turn INTEGER NOT NULL DEFAULT 0,   -- whether that one is in progress
    finished INTEGER NOT NULL DEFAULT 0,  -- how many of its turns have
    failed INTEGER NOT NULL DEFAULT 0,    -- how many have failed since one finished
    again REAL NOT NULL DEFAULT 0,        -- when a message may next start a turn, after one failed
    entered_after INTEGER NOT NULL DEFAULT 0   -- how many had finished when it last wrote in its journal
);
CREATE TABLE IF NOT EXISTS followed (     -- channels that are no session's own
    channel TEXT PRIMARY KEY, session TEXT NOT NULL, used REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (        -- what sessions have posted
    channel TEXT NOT NULL, n INTEGER NOT NULL, session TEXT NOT NULL, made REAL NOT NULL,
    entry TEXT,                           -- what it says, when it is an entry in the session's journal
    PRIMARY KEY (channel, n)
);
CREATE TABLE IF NOT EXISTS shown (        -- what the turn in progress was given
    session TEXT NOT NULL, channel TEXT NOT NULL, n INTEGER NOT NULL, PRIMARY KEY (session, channel, n)
);
CREATE TABLE IF NOT EXISTS taken (        -- what has been taken in, where the desk's place isn't past it yet
    channel TEXT NOT NULL, n INTEGER NOT NULL, PRIMARY KEY (channel, n)
);
"""


@dataclass(frozen=True)
class Session:
    id: str          # what it is called in Claude Code, and the label it posts under
    began: float     # when its process began to run it
    channel: str | None
    finished: int    # how many of its turns have
    failed: int      # how many have failed since one finished
    again: float     # when a message may next start a turn in it
    unentered: int   # how many turns have finished since it last wrote in its journal


Message = dict[str, Any]    # as the desk gives it


@dataclass(frozen=True)
class Entry:
    channel: str
    n: int
    made: float
    text: str


Key = tuple[str, int]    # a message: its channel, and its number there


@dataclass(frozen=True)
class _Route:
    by: str | None    # the session that posted the message, when one of this agent's did
    to: str | None    # the one it is for, when there is one open for it


@dataclass(frozen=True)
class _Present:
    """Who there is now for a message to go to."""
    open: frozenset[str]
    main: str | None


class Sessions:
    def __init__(self, data: Path) -> None:
        self.running = Running(data)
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
            for table in ("agent", "followed", "posts", "shown", "taken"):
                self._db.execute(f"DELETE FROM {table}")
            self._db.execute("UPDATE sessions SET channel = NULL, entered_after = finished")
            self._db.execute("INSERT INTO agent VALUES (?)", (name,))

    # -- sessions -------------------------------------------------------------------------------------

    def began(self, id: str, process: int, main: bool) -> Session:
        """A session is running in ``process``. One that was in the middle of a turn in another process died there, so
        what that turn was shown was never taken in."""
        with self._changing():
            for [other] in self._rows("SELECT id FROM sessions WHERE (process = ?2) <> (id = ?1)", id, process):
                self._ended(other)
            self._db.execute(
                "INSERT INTO sessions (id, process, main, began, used) VALUES (?1, ?2, ?3, ?4, ?4) "
                "ON CONFLICT (id) DO UPDATE SET process = ?2, main = ?3, used = ?4, "
                "began = CASE WHEN process = ?2 THEN began ELSE ?4 END", (id, process, main, time.time()))
        return self.session(id)

    def session(self, id: str) -> Session:
        return self._one("id = ?", id)

    def ended(self, id: str, process: int) -> None:
        """A process is done with a session, which another may be running by now."""
        with self._changing():
            for [running] in self._rows("SELECT id FROM sessions WHERE id = ? AND process = ?", id, process):
                self._ended(running)

    def _ended(self, id: str) -> None:
        self._db.execute("UPDATE sessions SET process = NULL, in_turn = 0 WHERE id = ?", (id,))
        self._db.execute("DELETE FROM shown WHERE session = ?", (id,))

    def forget_old(self) -> None:
        """Let go of what nothing has used for KEPT. A message in a channel that no session has any more goes to the main
        conversation, and a session resumed after that is given another channel."""
        self.running.forget_ended()
        open, before = json.dumps([*self._present().open]), time.time() - KEPT
        with self._changing():
            self._db.execute("DELETE FROM sessions WHERE used < ? AND id NOT IN (SELECT value FROM json_each(?))",
                             (before, open))
            self._db.execute("DELETE FROM followed WHERE used < ? OR session NOT IN (SELECT id FROM sessions)", (before,))
            self._db.execute("DELETE FROM shown WHERE session NOT IN (SELECT id FROM sessions)")
            self._db.execute("DELETE FROM posts WHERE made < ?", (before,))

    def running_in(self, process: int) -> Session | None:
        """The session a Claude Code process is running now. It changes during the process's life, as with /clear."""
        return self._one("process = ?", process)

    def _one(self, where: str, *values: object) -> Session | None:
        found = self._rows("SELECT id, began, channel, finished, failed, again, finished - entered_after FROM sessions "
                           f"WHERE {where}", *values)
        return next((Session(*row) for row in found), None)

    def _present(self) -> _Present:
        sessions = self._rows("SELECT id, process, began, in_turn, main FROM sessions WHERE process IS NOT NULL "
                              "ORDER BY began")
        listening = [id for id, process, *_ in sessions if self.running.has(process, LISTENER)]
        # The tools are looked for because a process that was killed never says that its turn is over.
        others = [id for id, process, began, in_turn, _ in sessions
                  if (in_turn or self.can_be_woken(process, began)) and self.running.has(process, TOOLS)]
        named = [id for id, *_, main in sessions if main and id in {*listening, *others}]
        return _Present(open=frozenset([*listening, *others]), main=next(iter([*named, *listening]), None))

    def can_be_woken(self, process: int, began: float) -> bool:
        """Whether a message can start a turn in the session a Claude Code process began to run then, or may be able to
        once its listener has started."""
        return self.running.has(process, LISTENER) or time.time() - began < STARTING

    # -- channels -------------------------------------------------------------------------------------

    def own(self, id: str, channel: str) -> None:
        """Give a session the channel just opened for it."""
        with self._changing():
            self._db.execute("UPDATE sessions SET channel = ? WHERE id = ?", (channel, id))

    def use(self, id: str, channel: str) -> None:
        """A session opened a channel, joined it or posted in it, and so follows it unless it is a session's own."""
        with self._changing():
            self._db.execute("INSERT OR REPLACE INTO followed SELECT ?1, ?2, ?3 "
                             "WHERE NOT EXISTS (SELECT 1 FROM sessions WHERE channel = ?1)", (channel, id, time.time()))

    def drop(self, channel: str) -> None:
        """Nothing more will come from this channel."""
        with self._changing():
            self._db.execute("UPDATE sessions SET channel = NULL WHERE channel = ?", (channel,))
            self._db.execute("DELETE FROM followed WHERE channel = ?", (channel,))

    def main(self) -> Session | None:
        """The main conversation, while one is open."""
        main = self._present().main
        return self.session(main) if main else None

    def is_own(self, channel: str) -> bool:
        """Whether a channel belongs to a session."""
        return bool(self._rows("SELECT 1 FROM sessions WHERE channel = ?", channel))

    # -- whose a message is ----------------------------------------------------------------------------

    def _routes(self, id: str, messages: Iterable[Message]) -> dict[Key, _Route]:
        """Session ``id``, which asks, is open."""
        messages, present = list(messages), self._present()
        here = present.open | {id}
        posted = {(channel, n): session for channel, n, session in self._rows(
            "SELECT channel, n, session FROM posts WHERE (channel, n) IN "
            "(SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?))",
            json.dumps([(m["channel"], n) for m in messages for n in (m["n"], m["answers"])]))}
        has = dict(self._rows(
            "SELECT channel, session FROM (SELECT channel, id AS session FROM sessions UNION ALL "
            "SELECT channel, session FROM followed) WHERE channel IN (SELECT value FROM json_each(?))",
            json.dumps([*{m["channel"] for m in messages}])))
        routes = {}
        for m in messages:
            channel = m["channel"]
            by, asked = (posted.get((channel, n)) for n in (m["n"], m["answers"]))
            routes[channel, m["n"]] = _Route(by, next(
                (s for s in (asked, has.get(channel)) if s in here and not (s == asked == by)), present.main))
        return routes

    def is_for(self, id: str, messages: Iterable[Message]) -> set[Key]:
        """Those of these messages that session ``id`` is to take in."""
        return {key for key, route in self._routes(id, messages).items() if route.to == id != route.by}

    def is_for_nobody(self, id: str, messages: Iterable[Message]) -> set[Key]:
        """Those of these messages that would only go to the session that posted them."""
        return {key for key, route in self._routes(id, messages).items() if route.by and route.to == route.by}

    def to_give(self, id: str, messages: Iterable[Message]) -> list[Message]:
        """Those of these messages that session ``id`` is to take in and no turn has been given."""
        messages = list(messages)
        mine, present = self.is_for(id, messages), self._present()
        given = set(self._rows(
            "SELECT channel, n FROM taken UNION SELECT channel, n FROM shown "
            "WHERE session = ?1 OR session IN (SELECT value FROM json_each(?2))", id, json.dumps([*present.open])))
        return [m for m in messages if (m["channel"], m["n"]) in mine - given]

    def going_to(self, id: str, most: int) -> list[str]:
        """The channels that a message for session ``id``, which is open, can come in: its own, then the ``most``
        recently used that it follows or has posted in, or that are the main conversation's to look after."""
        present = self._present()
        return [channel for [channel] in self._rows(
            "SELECT channel FROM (SELECT channel, id AS session, used, id = ?1 AS own FROM sessions "
            "WHERE channel IS NOT NULL UNION ALL SELECT channel, session, used, 0 FROM followed UNION ALL "
            "SELECT channel, session, made, 0 FROM posts WHERE session = ?1) "
            "WHERE session = ?1 OR (?2 AND session NOT IN (SELECT value FROM json_each(?3))) "
            "GROUP BY channel ORDER BY max(own) DESC, max(used) DESC LIMIT ?4",
            id, present.main == id, json.dumps([*present.open]), most)]

    # -- what has been taken in -------------------------------------------------------------------------

    def given_to(self, id: str) -> dict[str, int]:
        """The number past the last message the turn in progress was given, by channel."""
        return dict(self._rows("SELECT channel, max(n) + 1 FROM shown WHERE session = ? GROUP BY channel", id))

    def turn_began(self, id: str, turn: str) -> bool:
        """Whatever an earlier turn was shown and didn't finish with is shown again. False when ``turn`` had begun
        already."""
        with self._changing():
            began = self._db.execute("UPDATE sessions SET turn = ?2, in_turn = 1, used = ?3 WHERE id = ?1 AND turn IS NOT ?2",
                                     (id, turn, time.time())).rowcount
            if began:
                self._db.execute("DELETE FROM shown WHERE session = ?", (id,))
        return bool(began)

    def was_shown(self, id: str, messages: Iterable[Key]) -> None:
        """The turn in progress was given these."""
        with self._changing():
            self._db.executemany("INSERT OR IGNORE INTO shown VALUES (?, ?, ?)", [(id, *key) for key in messages])

    def turn_finished(self, id: str) -> None:
        """What the turn was shown is taken in."""
        with self._changing():
            self._db.execute("INSERT OR IGNORE INTO taken SELECT channel, n FROM shown WHERE session = ?", (id,))
            self._db.execute("DELETE FROM shown WHERE session = ?", (id,))
            self._db.execute("UPDATE sessions SET finished = finished + 1, failed = 0, again = 0, in_turn = 0 WHERE id = ?",
                             (id,))

    def turn_failed(self, id: str) -> None:
        """Nothing the turn was shown is taken in. It rings again, later each time, for as long as turns go on failing."""
        with self._changing():
            self._db.execute("DELETE FROM shown WHERE session = ?", (id,))
            self._db.execute("UPDATE sessions SET in_turn = 0, failed = failed + 1, again = ? + min(?, ? * (1 << min(failed, 20))) "
                             "WHERE id = ?", (time.time(), RETRY_LONGEST, RETRY_FIRST, id))

    def taken(self) -> dict[str, set[int]]:
        """What has been taken in, by channel, that the desk's place isn't known to be past."""
        found: dict[str, set[int]] = {}
        for channel, n in self._rows("SELECT channel, n FROM taken"):
            found.setdefault(channel, set()).add(n)
        return found

    def passed(self, channel: str, place: int | None) -> None:
        """The desk's place in a channel is ``place``, or there is none any more."""
        with self._changing():
            self._db.execute("DELETE FROM taken WHERE channel = ?1 AND (?2 IS NULL OR n < ?2)", (channel, place))

    # -- what sessions have posted ----------------------------------------------------------------------

    def posted(self, id: str, message: Message, entry: str | None) -> bool:
        """A session posted this, and so follows its channel. ``entry`` is what it says, when it is one in the session's
        journal. Returns whether any session is to take it in."""
        channel, n = message["channel"], message["n"]
        with self._changing():
            self._db.execute("INSERT OR IGNORE INTO posts VALUES (?, ?, ?, ?, ?)", (channel, n, id, time.time(), entry))
            if entry is not None:
                self._db.execute("UPDATE sessions SET entered_after = finished WHERE id = ?", (id,))
        self.use(id, channel)
        if not self.is_for_nobody(id, [message]):
            return True
        with self._changing():
            self._db.execute("INSERT OR IGNORE INTO taken VALUES (?, ?)", (channel, n))
        return False

    def entries(self, since: float, besides: str = "", most: int = -1) -> list[Entry]:
        """What sessions other than ``besides`` have written in their journals since then, oldest first: the latest
        ``most``, or all."""
        found = self._rows("SELECT channel, n, made, entry FROM posts WHERE entry IS NOT NULL AND made >= ? "
                           "AND session <> ? ORDER BY made DESC LIMIT ?", since, besides, most)
        return [Entry(*row) for row in reversed(found)]
