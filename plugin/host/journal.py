"""The journal: what each of an agent's sessions has said in its own channel that it did."""

from __future__ import annotations

from datetime import datetime

from host.desk import Gone
from host.host import Host, Message


def name(message: Message) -> str:
    """A message's lasting name, which every result that mentions it gives the parts of."""
    return f"{message['channel']}/{message['n']}"


def entries(host: Host, since: datetime, besides: str | None = None) -> list[Message]:
    """What the sessions have entered since then, oldest first. An entry is what a session posts in its own channel in
    answer to nothing."""
    found = []
    for session, channel in host.sessions.journals(since.timestamp()):
        if session != besides:
            try:
                found += [m for m in host.read_all(channel, since) if m["session"] == session and m["answers"] is None]
            except Gone:
                host.sessions.drop(channel)
    return sorted(found, key=lambda m: m["posted"])
