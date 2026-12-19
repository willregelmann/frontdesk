"""Listening: one line printed for each time messages should start a turn in the session that started this.

The line says who posted and where, and never what they said: the turn it starts is shown that as it begins, with
whatever else is waiting.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import traceback
from contextlib import closing
from typing import IO

from machine_signin import NotSignedIn, SignInError

from host.desk import Refused
from host.host import WAKINGS, Host, Message, by_person
from host.running import LISTENER
from host.sessions import Key, Session

LOOK_EVERY, LOOK_SELDOM = 15, 300   # seconds between looks: while the desk answers, and the most while it doesn't
STREAMS = 20                        # the most channels with a stream: a message in another is found by the next look
NOTICE_EVERY = 1                    # seconds between looks at whether Claude Code is still there, and which session it runs


class Listener:
    def __init__(self, host: Host, process: int) -> None:
        self.host, self.process = host, process
        self._beside: IO | None = None
        self._turns: tuple[str, int, int] | None = None   # the session, and how many of its turns had finished and failed
        self._rung: set[Key] = set()                      # the messages a line was printed for since
        self._arrived = threading.Event()                 # a stream says there is something to look for
        self._due, self._delay = 0.0, LOOK_EVERY          # when the next look is, whatever the streams say
        self._refused: tuple[int, int] | None = None      # the sign-in the desk no longer accepts
        self._wanted: set[str] = set()                    # the channels to have a stream for
        self._streams: set[str] = set()                   # those with one
        self._tried: set[str] = set()                     # those one was opened for since the last look that was due

    def run(self) -> None:
        """Listen for whichever session the process runs, until the process ends."""
        while os.getppid() == self.process:
            self._beside = self._beside or self.host.sessions.running.beside(self.process, LISTENER)
            if self._beside:
                try:
                    self._listen()
                except Exception:
                    # Nothing else would notice that this had stopped, and the next round may go better.
                    traceback.print_exc()
                    self._look_later()
            self._arrived.wait(NOTICE_EVERY)

    def _listen(self) -> None:
        arrived = self._arrived.is_set()
        self._arrived.clear()
        session = self.host.sessions.running_in(self.process)
        if session is None or time.time() < session.again or self._refused == self._signin():
            return
        self._refused = None
        turns = (session.id, session.finished, session.failed)
        if turns != self._turns:
            # A line printed during a turn may have joined it and brought nothing, and a turn that failed took nothing in.
            self._turns, arrived = turns, True
            self._rung.clear()
        due = time.monotonic() >= self._due
        if due:
            self._tried.clear()
        if due or arrived:
            try:
                self._look(session)
            except NotSignedIn as refusal:
                self._refused, self._due = self._signin(), 0.0
                if self.host.desk.signin.known:
                    self._print(f"{refusal}. No message reaches this agent until a person approves it again, with: "
                                f"{self.host.put_command()} connect {self.host.desk.signin.known['url']}")
                return
            except (SignInError, Refused):
                self._look_later()
                return
            self._due, self._delay = time.monotonic() + LOOK_EVERY, LOOK_EVERY
        if self._delay == LOOK_EVERY:
            self._follow(session)

    def _look_later(self) -> None:
        self._delay = min(self._delay * 2, LOOK_SELDOM)
        self._due = time.monotonic() + self._delay

    def _signin(self) -> tuple[int, int]:
        """Which sign-in this agent has now. Only another can be accepted after one was refused."""
        try:
            file = self.host.desk.signin.file.stat()
            return file.st_ino, file.st_mtime_ns
        except FileNotFoundError:
            return 0, 0

    def _look(self, session: Session) -> None:
        ringing: dict[str, list[Message]] = {}
        for message in self.host.waiting(session):
            channel, n = message["channel"], message["n"]
            if message["arrive"] == "wake" and self.host.is_for_agent(message) and (channel, n) not in self._rung:
                ringing.setdefault(channel, []).insert(0, message)
        said = []
        for channel, messages in ringing.items():
            by_agents = [] if all(by_person(m) or self.host.held(m) for m in messages) else (
                self.host.unanswered_by_people(session, channel)[:WAKINGS])
            waking = [m for m in messages if by_person(m) or self.host.held(m) or m["n"] in by_agents]
            if waking:
                self._rung.update((channel, m["n"]) for m in waking)
                said.append(f"new in {channel}, up to message {waking[-1]['n']}, from "
                            + " and ".join(dict.fromkeys(m["from"] for m in waking)))
        if said:
            self._print("; ".join(said))

    @staticmethod
    def _print(line: str) -> None:
        try:
            print(f"Front Desk: {line}", flush=True)
        except BrokenPipeError:
            sys.exit("nothing reads what this prints any more")

    # -- streams --------------------------------------------------------------------------------------

    def _follow(self, session: Session) -> None:
        """Have a stream for each channel that reaches the session, so that a message there is found at once. Opening one
        sets off a look as well, for what was posted before it."""
        wanted = self.host.sessions.going_to(session.id, STREAMS)
        self._wanted = set(wanted)
        for channel in wanted:
            if len(self._streams) < STREAMS and channel not in self._streams | self._tried:
                self._streams.add(channel)
                self._tried.add(channel)
                threading.Thread(target=self._stream, args=(channel,), daemon=True).start()

    def _stream(self, channel: str) -> None:
        try:
            with closing(self.host.desk.arrivals(channel)) as arrivals:
                for arrived in arrivals:
                    if channel not in self._wanted:
                        return
                    if arrived:
                        self._arrived.set()
        except Refused:
            self._refused_a_stream(channel)
        except SignInError:
            pass   # another is opened after the next look that is due
        finally:
            self._streams.discard(channel)

    def _refused_a_stream(self, channel: str) -> None:
        """The channel is closed, or the agent can't read it any more, or its sign-in was withdrawn."""
        try:
            if not self.host.is_open(channel):
                self.host.sessions.drop(channel)
        except (SignInError, Refused):
            pass   # it isn't known to be the channel
