"""Listening: one line printed for each time messages should start a turn in the session that started this.

The line says who posted and where, and never what they said: the turn it starts is shown that as it begins, with
whatever else is waiting.
"""

from __future__ import annotations

import os
import threading
import time

from machine_signin import SignInError

from host.desk import Gone, Refused
from host.host import WAKINGS, Host, Message, by_person
from host.sessions import Session

LOOK_EVERY = 15     # seconds: how soon a message is found in a channel no stream is open for
STREAMS = 20        # the most channels with one
NOTICE_EVERY = 1    # seconds between looks at whether Claude Code is still there, and which session it runs


class Listener:
    def __init__(self, host: Host, process: int) -> None:
        self.host, self.process = host, process
        self._arrived = threading.Event()  # something may have: it is time to look
        self._streams: set[str] = set()    # the channels one is open for
        self._tried: set[str] = set()      # and those one was opened for in the last LOOK_EVERY, whether or not it lasted
        self._rung: dict[str, int] = {}    # the newest message a line has been printed for, by channel, since a turn
        self._finished = 0                 # last finished, which is how many had

    def run(self) -> None:
        """Listen for whichever session the process runs, until the process ends."""
        while self._process_runs():
            session = self.host.sessions.running_in(self.process)
            if session is None:
                time.sleep(NOTICE_EVERY)
                continue
            with self.host.sessions.listening_for(session.id) as alone:
                if alone:
                    self._listen(session.id)
                else:
                    time.sleep(NOTICE_EVERY)

    def _process_runs(self) -> bool:
        return os.getppid() == self.process

    def _listen(self, id: str) -> None:
        self._rung.clear()
        due = 0.0
        while self._process_runs():
            session = self.host.sessions.running_in(self.process)
            if session is None or session.id != id:
                return
            if session.finished != self._finished:
                # A line printed during a turn may have joined it, and brought nothing.
                self._finished = session.finished
                self._rung.clear()
                self._arrived.set()
            if time.monotonic() >= due:
                due = time.monotonic() + LOOK_EVERY
                self._tried.clear()
                self._arrived.set()
            if self._arrived.is_set():
                self._arrived.clear()
                try:
                    self._look(session)
                except (SignInError, Refused):
                    pass   # the turn hook says what is wrong, and the next look tries again
            self._follow(session)
            self._arrived.wait(NOTICE_EVERY)

    def _follow(self, session: Session) -> None:
        """Open a stream for each channel that goes to the session, so that a message there is found at once. Opening one
        sets off a look as well, for what was posted before it."""
        for channel in self.host.sessions.going_to(session.id, STREAMS):
            if channel not in self._streams | self._tried:
                self._streams.add(channel)
                self._tried.add(channel)
                threading.Thread(target=self._stream, args=(channel,), daemon=True).start()

    def _look(self, session: Session) -> None:
        ringing: dict[str, list[Message]] = {}
        for message in self.host.waiting(session):
            if self._rings(session, message):
                ringing.setdefault(message["channel"], []).insert(0, message)
        spent = {channel: self.host.unanswered_by_people(session, channel)[:WAKINGS]
                 for channel, messages in ringing.items() if not all(by_person(m) for m in messages)}
        said = []
        for channel, messages in ringing.items():
            waking = [m for m in messages if by_person(m) or m["n"] in spent[channel]]
            if waking:
                self._rung[channel] = waking[-1]["n"]
                said.append(f"new in {channel}, up to message {waking[-1]['n']}, from "
                            + " and ".join(dict.fromkeys(m["from"] for m in waking)))
        if said:
            print("Front Desk: " + "; ".join(said), flush=True)

    def _rings(self, session: Session, message: Message) -> bool:
        """Whether a waiting message is one to start a turn for, and no line or turn has brought it yet."""
        channel, n = message["channel"], message["n"]
        return (message["arrive"] == "wake" and self.host.is_for_agent(message) and n > self._rung.get(channel, 0)
                and n >= (self.host.sessions.reached(session.id, channel) or 0))

    def _stream(self, channel: str) -> None:
        try:
            for _ in self.host.desk.arrivals(channel):
                self._arrived.set()
        except Gone:
            self.host.sessions.drop(channel)
        except (SignInError, Refused):
            pass   # the next look opens another
        finally:
            self._streams.discard(channel)
