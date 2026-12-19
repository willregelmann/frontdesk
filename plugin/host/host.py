"""This agent at the desk, from one machine: what the desk says, and what is kept here about its sessions."""

from __future__ import annotations

import fcntl
import os
import shlex
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from machine_signin import SignIn

from host.desk import Desk, Refused
from host.sessions import Message, Session, Sessions

WAKINGS = 10                   # messages from agents that may wake a session, in one channel in one spell
SPELL = timedelta(days=1)      # how far back that counts
PAGE = 200                     # the most the desk returns at once
ASKING = 2                     # seconds a desk has to refuse being asked before the person is told a page is opening


class Host:
    def __init__(self, data: Path) -> None:
        self.data = data
        self.desk = Desk(SignIn(data / "signin.json"))
        self.sessions = Sessions(data)

    @property
    def agent(self) -> str:
        """The agent's name at the desk."""
        return self.sessions.agent or self._named(self.desk("waiting", limit=1))

    @property
    def answers_to(self) -> str | None:
        """The person this agent answers to, whose name its own is under. None when the sign-in is a person's."""
        return self.agent.rpartition("/")[0] or None

    def put_command(self) -> str:
        """Keep a command in the data directory that runs this version of the plugin for this agent, and say how to run
        it. The plugin's own directory changes with each version."""
        command, launch = self.data / "desk", Path(__file__).parent.parent / "launch"
        new = self.data / f"desk.{os.getpid()}"
        new.write_text(f'#!/bin/sh\nexec {shlex.quote(str(launch))} {shlex.quote(str(self.data))} "$@"\n')
        new.chmod(0o755)
        new.replace(command)
        return shlex.quote(str(command))

    def approving(self, address: str) -> str:
        """Start asking the desk at ``address`` to let this agent in, in a process of its own that opens the page to
        approve it in the browser and waits for the person. Only one waits at a time. Returns what to tell them."""
        with tempfile.NamedTemporaryFile("w+", dir=self.data, prefix="connecting.") as said:
            asking = subprocess.Popen([Path(__file__).parent.parent / "launch", self.data, "connect", address],
                                      stdin=subprocess.DEVNULL, stdout=said, stderr=subprocess.STDOUT,
                                      start_new_session=True)
            try:
                asking.wait(ASKING)
            except subprocess.TimeoutExpired:
                return (f"Front Desk: approve this agent on {address} in the page opening in your browser. Sessions "
                        "already open join the desk when their next turn begins. If no page opened, run: "
                        f"{self.put_command()} connect {address}")
            said.seek(0)   # the process shares the file's offset, and left it at the end
            return said.read().strip()

    def first_asking(self, address: str) -> bool:
        """Whether this is the first time a desk is to be asked to let this agent in without anyone saying to. A person who
        let that page go isn't shown it again until they ask for it."""
        asked = self.data / "asked"
        if asked.exists() and asked.read_text() == address:
            return False
        asked.write_text(address)
        return True

    @contextmanager
    def alone(self, what: str) -> Iterator[None]:
        """Do something while no other process of this agent's does it."""
        with (self.data / what).open("a") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            yield

    def _named(self, waiting: dict[str, Any]) -> str:
        self.sessions.belong_to(waiting["you"])
        return waiting["you"]

    def waiting(self, session: Session) -> list[Message]:
        """What is waiting for a session to be shown, newest first and without its text."""
        found = self.desk("waiting", session=session.id, limit=PAGE)
        self._named(found)
        return self.sessions.to_give(session.id, found["messages"])

    def wrote(self, session: Session, message: Message) -> bool:
        """Whether a session posted this. The desk verifies who a message is from and not which session, so a session's
        label on anyone else's message says nothing."""
        return message["from"] == self.agent and message["session"] == session.id

    def held(self, message: Message) -> bool:
        """Whether this agent held this until later, to be told it then."""
        return message["from"] == self.agent and message.get("held_until") is not None

    def read(self, channel: str, **where: Any) -> dict[str, Any]:
        """A channel's messages, moving nobody's place."""
        return self.desk("read", channel=channel, keep_place=True, **where)

    def move_places(self, id: str) -> None:
        """Move the desk's place in each channel where something has been taken in, to the first message that a session
        is still to take in. Session ``id``, which asks, is here."""
        with self.alone("moving"):
            # The desk puts a place wherever it is told, so one worked out before another session moved it would undo that.
            for channel, taken in self.sessions.taken().items():
                try:
                    place = self._first_left(id, channel, taken)
                    self.desk("read", channel=channel, start=place, limit=1)
                except Refused:
                    place = None   # the agent can't read there any more
                self.sessions.passed(channel, place)

    def _first_left(self, id: str, channel: str, taken: set[int]) -> int:
        page = self.read(channel, limit=PAGE)
        while True:
            done = taken | {n for _, n in self.sessions.is_for_nobody(id, page["messages"])}
            for message in page["messages"]:
                # The desk lists what the agent posted without saying which session it was as waiting for none of them.
                unsaid = message["from"] == self.agent and message["session"] is None and not self.held(message)
                if message["n"] not in done and not unsaid:
                    return message["n"]
            if not page["more"]:
                return page["next"]
            page = self.read(channel, start=page["next"], limit=PAGE)

    def is_open(self, channel: str) -> bool:
        """Whether this agent can be told more in a channel. Raises Refused when the desk won't say."""
        try:
            return not self.read(channel, start=1, limit=1)["closed"]
        except Refused:
            # A refusal can also be a fault at the desk, and a session would lose its channel over it.
            return any(c["id"] == channel and not c["closed"] for c in self.desk("find", name=self.agent)["your_channels"])

    def read_all(self, channel: str, since: datetime) -> list[Message]:
        page = self.read(channel, since=since.isoformat(), limit=PAGE)
        messages = page["messages"]
        while page["more"]:
            page = self.read(channel, start=page["next"], limit=PAGE)
            messages += page["messages"]
        return messages

    def is_for_agent(self, message: Message) -> bool:
        """Whether its sender means it for this agent: the members it names, or everyone when it names none."""
        return not message["for"] or self.agent in message["for"]

    def reaching_others(self, session: Session) -> str:
        """How a session reaches another of this agent's."""
        main = self.sessions.main()
        to_main = (f"The main conversation is reached by a post in {main.channel}. "
                   if main and main.channel and main.id != session.id else "")
        return (f"{to_main}Another session is reached by a post in its own channel, which its journal entries are in, while "
                "it is open. An answer to a post comes back to the session that posted it.")

    def unanswered_by_people(self, session: Session, channel: str) -> list[int]:
        """The waking messages agents have posted in a channel for this session, in the last spell and since a person
        last posted there. Only the first WAKINGS of them start a turn, so two agents can't answer each other
        without end."""
        wakings: list[int] = []
        for message in self.read_all(channel, since=datetime.now(UTC) - SPELL):
            if by_person(message):
                wakings = []
            elif self.held(message):
                continue
            elif message["arrive"] == "wake" and not self.wrote(session, message) and self.is_for_agent(message):
                wakings.append(message["n"])
        return wakings


def by_person(message: Message) -> bool:
    """Whether a person posted this themselves. One with a session's label was posted by a session, whoever that
    session acts as."""
    return message["from_kind"] == "person" and message["session"] is None
