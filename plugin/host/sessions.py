"""What the agent keeps about its own sessions on this machine. One database in the plugin's data directory, shared by
every process of every session.

- A session is here while a message can start a turn in it, or a turn is in progress in it.
- Each session has its own channel. Any other channel is followed by the session that last opened it, joined it or
  posted in it, or that took the place of that one with /clear.
- A channel carried from a chat is attached: the session it was started for follows it whoever posts there.
- A message that answers one a session posted is for that session. Any other is for the session its channel belongs to or
  is followed by, however long that one is away: it waits for it. Only in a channel nobody follows is it for the session
  here that began first, of those a message can start a turn in. A chat's channel that nobody follows yet waits for the
  session being started for it.
- A channel whose session was forgotten is nobody's: what comes there is taken in by no session, until one posts there.
- A waking message a session posts in its own channel is for that session as well, so it can ask itself something. One
  that answers somebody else, or names only others, is for them.
- A session that /clear put in another's place began when that one did.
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

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent (name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    process INTEGER UNIQUE,               -- the Claude Code process it runs in, until it is known to have ended
    began REAL NOT NULL,                  -- when that process began to run it
    since REAL NOT NULL,                  -- when it began, however often it was restarted
    listened INTEGER NOT NULL DEFAULT 0,  -- whether a message has been able to start a turn in it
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
CREATE TABLE IF NOT EXISTS attached (     -- of those followed, the ones that stay with their session
    channel TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS forgotten (    -- channels whose session was forgotten, which nobody takes in
    channel TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS posts (        -- what sessions have posted
    channel TEXT NOT NULL, n INTEGER NOT NULL, session TEXT NOT NULL, made REAL NOT NULL,
    entry TEXT,                           -- what it says, when it is an entry in the session's journal
    PRIMARY KEY (channel, n)
);
CREATE TABLE IF NOT EXISTS shown (        -- what the turn in progress was given
    session TEXT NOT NULL, channel TEXT NOT NULL, n INTEGER NOT NULL, PRIMARY KEY (session, channel, n)
);
CREATE TABLE IF NOT EXISTS rung (         -- what a turn was to be started for, since one last finished or failed
    session TEXT NOT NULL, channel TEXT NOT NULL, n INTEGER NOT NULL, PRIMARY KEY (session, channel, n)
);
CREATE TABLE IF NOT EXISTS refused (      -- the sign-in that each session was told the desk no longer accepts
    session TEXT PRIMARY KEY, signin TEXT NOT NULL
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
    in_turn: bool    # whether a turn is in progress in it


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
    by: str | None      # the session that posted the message, when one of this agent's did
    to: str | None      # the one it is for
    nobody: bool = False   # whether no session is to take it in


@dataclass(frozen=True)
class _Present:
    """Who there is now for a message to go to."""
    here: frozenset[str]
    longest: str | None     # the one of those that began first, of those a message can start a turn in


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
            for table in ("agent", "followed", "attached", "forgotten", "posts", "shown", "rung", "taken"):
                self._db.execute(f"DELETE FROM {table}")
            self._db.execute("UPDATE sessions SET channel = NULL, entered_after = finished")
            self._db.execute("INSERT INTO agent VALUES (?)", (name,))

    # -- sessions -------------------------------------------------------------------------------------

    def began(self, id: str, process: int, cleared: bool = False) -> Session:
        """A session is running in ``process``. It is there in place of the one that was, when that was ``cleared``. One
        that was in the middle of a turn in another process died there, so what that turn was shown was never taken in."""
        now, open_since = time.time(), None
        with self._changing():
            for other, since in self._rows("SELECT id, since FROM sessions WHERE (process = ?2) <> (id = ?1)", id, process):
                self._ended(other)
                if cleared and other != id:
                    open_since = since
                    self._db.execute("UPDATE followed SET session = ? WHERE session = ?", (id, other))
            self._db.execute(
                "INSERT INTO sessions (id, process, began, since, used) VALUES (?1, ?2, ?3, ?3, ?3) "
                "ON CONFLICT (id) DO UPDATE SET process = ?2, used = ?3, began = CASE WHEN process = ?2 THEN began ELSE ?3 END",
                (id, process, now))
            if open_since:
                self._db.execute("UPDATE sessions SET since = ? WHERE id = ?", (open_since, id))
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
        for table in ("shown", "rung", "refused"):
            self._db.execute(f"DELETE FROM {table} WHERE session = ?", (id,))

    def forget_old(self) -> None:
        """Let go of the sessions nothing has used for KEPT. Their channels are nobody's from then on, and a session
        resumed after that is given another channel. A chat keeps its session, which a message brings back."""
        self.running.forget_ended()
        gone = "SELECT id FROM sessions WHERE used < ?1 AND id NOT IN (SELECT value FROM json_each(?2))"
        theirs = f"channel NOT IN (SELECT channel FROM attached) AND (session IN ({gone}) OR session NOT IN (SELECT id FROM sessions))"
        values = time.time() - KEPT, json.dumps([*self._present().here])
        with self._changing():
            self._db.execute(f"INSERT OR IGNORE INTO forgotten SELECT channel FROM sessions WHERE id IN ({gone}) "
                             "AND channel IS NOT NULL", values)
            self._db.execute(f"INSERT OR IGNORE INTO forgotten SELECT channel FROM followed WHERE {theirs}", values)
            self._db.execute(f"DELETE FROM followed WHERE {theirs}", values)
            self._db.execute(f"DELETE FROM sessions WHERE id IN ({gone})", values)
            for table in ("shown", "rung", "refused"):
                self._db.execute(f"DELETE FROM {table} WHERE session NOT IN (SELECT id FROM sessions)")
            self._db.execute("DELETE FROM posts WHERE made < ?", (values[0],))

    def running_in(self, process: int) -> Session | None:
        """The session a Claude Code process is running now. It changes during the process's life, as with /clear."""
        return self._one("process = ?", process)

    def _one(self, where: str, *values: object) -> Session | None:
        found = self._rows("SELECT id, began, channel, finished, failed, again, finished - entered_after, in_turn FROM sessions "
                           f"WHERE {where}", *values)
        return next((Session(*row) for row in found), None)

    def _present(self) -> _Present:
        here, longest = set(), None
        for id, process, in_turn, listened in self._rows(
                "SELECT id, process, in_turn, listened FROM sessions WHERE process IS NOT NULL ORDER BY since"):
            listens = self.is_listening(process)
            # A process that was killed never says that its turn is over.
            if listens or (in_turn and self.running.has(process, TOOLS)):
                here.add(id)
                if listens > listened:
                    with self._changing():
                        self._db.execute("UPDATE sessions SET listened = 1 WHERE id = ?", (id,))
                if longest is None and (listens or listened):
                    longest = id
        return _Present(here=frozenset(here), longest=longest)

    def is_listening(self, process: int) -> bool:
        """Whether a message can start a turn in the session a Claude Code process runs."""
        return self.running.has(process, LISTENER)

    # -- channels -------------------------------------------------------------------------------------

    def own(self, id: str, channel: str) -> None:
        """Give a session the channel just opened for it."""
        with self._changing():
            self._db.execute("UPDATE sessions SET channel = ? WHERE id = ?", (channel, id))

    def use(self, id: str, channel: str) -> None:
        """A session opened a channel, joined it or posted in it, and so follows it unless it is a session's own."""
        with self._changing():
            self._db.execute("DELETE FROM forgotten WHERE channel = ?", (channel,))
            self._db.execute("INSERT OR REPLACE INTO followed SELECT ?1, ?2, ?3 "
                             "WHERE NOT EXISTS (SELECT 1 FROM sessions WHERE channel = ?1) "
                             "AND NOT EXISTS (SELECT 1 FROM attached WHERE channel = ?1)", (channel, id, time.time()))

    def attach(self, channel: str, id: str) -> None:
        """A channel carried from a chat is this session's, and stays so whoever posts there."""
        with self._changing():
            self._db.execute("DELETE FROM forgotten WHERE channel = ?", (channel,))
            self._db.execute("INSERT OR IGNORE INTO attached VALUES (?)", (channel,))
            self._db.execute("INSERT OR REPLACE INTO followed VALUES (?, ?, ?)", (channel, id, time.time()))

    def attached(self) -> dict[str, str]:
        """The session of each chat, by its channel."""
        return dict(self._rows("SELECT channel, session FROM followed JOIN attached USING (channel)"))

    def is_running(self, id: str) -> bool:
        """Whether a process is running a session, even one that no message can start a turn in."""
        return any(self.running.has(process, TOOLS) for [process] in self._rows(
            "SELECT process FROM sessions WHERE id = ? AND process IS NOT NULL", id))

    def drop(self, channel: str) -> None:
        """Nothing more will come from this channel."""
        with self._changing():
            self._db.execute("UPDATE sessions SET channel = NULL WHERE channel = ?", (channel,))
            for table in ("followed", "attached", "forgotten"):
                self._db.execute(f"DELETE FROM {table} WHERE channel = ?", (channel,))

    def is_own(self, channel: str) -> bool:
        """Whether a channel belongs to a session."""
        return bool(self._rows("SELECT 1 FROM sessions WHERE channel = ?", channel))

    # -- whose a message is ----------------------------------------------------------------------------

    def _routes(self, messages: Iterable[Message]) -> dict[Key, _Route]:
        messages = list(messages)
        posted = {(channel, n): session for channel, n, session in self._rows(
            "SELECT channel, n, session FROM posts WHERE (channel, n) IN "
            "(SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?))",
            json.dumps([(m["channel"], n) for m in messages for n in (m["n"], m["answers"])]))}
        channels = json.dumps([*{m["channel"] for m in messages}])
        has, own = {}, {}
        for channel, session, is_own in self._rows(
                "SELECT channel, session, own FROM (SELECT channel, id AS session, 1 AS own FROM sessions UNION ALL "
                "SELECT channel, session, 0 FROM followed) WHERE channel IN (SELECT value FROM json_each(?))", channels):
            has[channel] = session
            if is_own:
                own[channel] = session
        forgotten = {channel for [channel] in self._rows(
            "SELECT channel FROM forgotten WHERE channel IN (SELECT value FROM json_each(?))", channels)}
        longest = self._present().longest if any(m["channel"] not in has for m in messages) else None
        routes = {}
        for m in messages:
            channel = m["channel"]
            by, asked = (posted.get((channel, n)) for n in (m["n"], m["answers"]))
            # A session that answers its own message is adding to it, wherever it is.
            to = next((s for s in (asked if asked != by else None, has.get(channel)) if s), None)
            to_itself = (by is not None and own.get(channel) == by and m["arrive"] == "wake"
                         and (m["answers"] is None or asked == by) and (not m["for"] or self.agent in m["for"]))
            if to is None and channel in forgotten:
                routes[channel, m["n"]] = _Route(by, None, nobody=True)
            elif to is None and m.get("carried_by"):
                routes[channel, m["n"]] = _Route(by, None)   # for the session being started for it
            else:
                routes[channel, m["n"]] = _Route(None if to_itself else by, to or longest)
        return routes

    def is_for(self, id: str, messages: Iterable[Message]) -> set[Key]:
        """Those of these messages that session ``id`` is to take in."""
        return {key for key, route in self._routes(messages).items() if route.to == id != route.by}

    def is_for_nobody(self, id: str, messages: Iterable[Message]) -> set[Key]:
        """Those of these messages that would go to no session, or only to the one that posted them."""
        return {key for key, route in self._routes(messages).items() if route.nobody or route.by and route.to == route.by}

    def to_bring_back(self, messages: Iterable[Message]) -> dict[str, str]:
        """The sessions of chats that aren't here and have one of these messages to take in, each with its channel."""
        messages, chats, here = list(messages), {*self.attached().values()}, self._present().here
        taken = set(self._rows("SELECT channel, n FROM taken"))
        return {route.to: channel for (channel, n), route in self._routes(messages).items()
                if route.to in chats - here and route.to != route.by and (channel, n) not in taken}

    def is_waiting(self, id: str, message: Message) -> bool:
        """Whether the session a message is for isn't here to be given it."""
        [route] = self._routes([message]).values()
        return route.to is not None and route.to not in self._present().here

    def to_give(self, id: str, messages: Iterable[Message]) -> list[Message]:
        """Those of these messages that session ``id`` is to take in and no turn has been given. Those that are nobody's
        are taken in as they are found, so that the desk's place moves past them."""
        messages = list(messages)
        routes, present = self._routes(messages), self._present()
        mine = {key for key, route in routes.items() if route.to == id != route.by}
        if nobody := [key for key, route in routes.items() if route.nobody]:
            with self._changing():
                self._db.executemany("INSERT OR IGNORE INTO taken VALUES (?, ?)", nobody)
        given = set(self._rows(
            "SELECT channel, n FROM taken UNION SELECT channel, n FROM shown "
            "WHERE session = ?1 OR session IN (SELECT value FROM json_each(?2))", id, json.dumps([*present.here])))
        return [m for m in messages if (m["channel"], m["n"]) in mine - given]

    def going_to(self, id: str, most: int) -> list[str]:
        """The channels that a message for session ``id`` can come in: its own, then the ``most`` recently used that it
        follows or has posted in. One in a channel nobody follows is found by looking at what is waiting."""
        return [channel for [channel] in self._rows(
            "SELECT channel FROM (SELECT channel, id AS session, used, 1 AS own FROM sessions "
            "WHERE id = ?1 AND channel IS NOT NULL UNION ALL SELECT channel, session, used, 0 FROM followed UNION ALL "
            "SELECT channel, session, made, 0 FROM posts WHERE session = ?1) "
            "WHERE session = ?1 GROUP BY channel ORDER BY max(own) DESC, max(used) DESC LIMIT ?2", id, most)]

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
            self._turn_ended(id)
            self._db.execute("UPDATE sessions SET finished = finished + 1, failed = 0, again = 0, in_turn = 0 WHERE id = ?",
                             (id,))

    def turn_failed(self, id: str) -> None:
        """Nothing the turn was shown is taken in. It rings again, later each time, for as long as turns go on failing."""
        with self._changing():
            self._turn_ended(id)
            self._db.execute("UPDATE sessions SET in_turn = 0, failed = failed + 1, again = ? + min(?, ? * (1 << min(failed, 20))) "
                             "WHERE id = ?", (time.time(), RETRY_LONGEST, RETRY_FIRST, id))

    def _turn_ended(self, id: str) -> None:
        """What rang during the turn may have joined it and brought nothing, and one that failed took nothing in, so
        whatever is still waiting rings again."""
        self._db.execute("DELETE FROM shown WHERE session = ?", (id,))
        self._db.execute("DELETE FROM rung WHERE session = ?", (id,))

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

    # -- what its listener has said -----------------------------------------------------------------------

    def rung(self, id: str) -> set[Key]:
        """The messages a turn was to be started for since one last finished or failed."""
        return set(self._rows("SELECT channel, n FROM rung WHERE session = ?", id))

    def rang(self, id: str, messages: Iterable[Key]) -> None:
        with self._changing():
            self._db.executemany("INSERT OR IGNORE INTO rung VALUES (?, ?, ?)", [(id, *key) for key in messages])

    def was_told_of_refusal(self, id: str, signin: str) -> bool:
        """Whether a session has been told that the desk no longer accepts this sign-in."""
        return bool(self._rows("SELECT 1 FROM refused WHERE session = ? AND signin = ?", id, signin))

    def told_of_refusal(self, id: str, signin: str) -> None:
        with self._changing():
            self._db.execute("INSERT OR REPLACE INTO refused VALUES (?, ?)", (id, signin))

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
