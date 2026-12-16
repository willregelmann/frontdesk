"""This agent at the desk, from one machine: what the desk says, and what is kept here about its sessions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from machine_signin import SignIn

from host.desk import Desk
from host.sessions import Session, Sessions

WAKINGS = 10                   # messages from agents that may wake a session, in one channel in one spell
SPELL = timedelta(days=1)      # how far back that counts
PAGE = 200                     # the most the desk returns at once

Message = dict[str, Any]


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

    def _named(self, waiting: dict[str, Any]) -> str:
        self.sessions.belong_to(waiting["you"])
        return waiting["you"]

    def waiting(self, session: Session) -> list[Message]:
        """What is waiting for a session to be shown, newest first and without its text."""
        found = self.desk("waiting", session=session.id, places=self.sessions.places(session.id), limit=PAGE)
        self._named(found)
        return [m for m in found["messages"] if self.sessions.goes_to(session.id, m["channel"])]

    def read(self, channel: str, **where: Any) -> dict[str, Any]:
        """A channel's messages, moving nobody's place."""
        return self.desk("read", channel=channel, keep_place=True, **where)

    def reached(self, session: Session, channel: str) -> int:
        """The next message in a channel that a session hasn't been given: by its own place, or else by the desk's."""
        kept = self.sessions.reached(session.id, channel)
        if kept is not None:
            return kept
        page = self.read(channel, limit=1)
        return page["messages"][0]["n"] if page["messages"] else page["next"]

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

    def unanswered_by_people(self, session: Session, channel: str) -> list[int]:
        """The waking messages agents have posted in a channel for this session, in the last spell and since a person
        last posted there. Only the first WAKINGS of them start a turn, so two agents can't answer each other
        without end."""
        wakings: list[int] = []
        for message in self.read_all(channel, since=datetime.now(UTC) - SPELL):
            if by_person(message):
                wakings = []
            elif message["arrive"] == "wake" and message["session"] != session.id and self.is_for_agent(message):
                wakings.append(message["n"])
        return wakings


def by_person(message: Message) -> bool:
    """Whether a person posted this themselves. One with a session's label was posted by a session, whoever that
    session acts as."""
    return message["from_kind"] == "person" and message["session"] is None
