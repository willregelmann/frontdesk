"""What each command does. Every one is for the agent whose data directory it is given."""

from __future__ import annotations

import json
import os
import sys
from argparse import Namespace
from datetime import UTC, datetime, timedelta

from machine_signin import SignInError

from host import journal as journal_
from host import moments
from host import tools as tools_
from host.desk import Refused
from host.host import Host
from host.listen import Listener

APPROVAL = 900   # seconds a person has to approve


def hook(asked: Namespace) -> None:
    given = moments.handle(Host(asked.data), json.load(sys.stdin))
    if given:
        print(json.dumps(given))


def tools(asked: Namespace) -> None:
    tools_.serve(Host(asked.data), os.getppid())


def listen(asked: Namespace) -> None:
    Listener(Host(asked.data), int(os.environ["CLAUDE_PID"])).run()


def connect(asked: Namespace) -> str | None:
    host, address = Host(asked.data), asked.address.rstrip("/")
    try:
        host.desk.signin.connect(address, name="Claude Code", wait=APPROVAL, scope="frontdesk",
                                 resource=f"{address}/mcp", pasted=sys.stdin)
        agent = host.desk("waiting", limit=1)["you"]
    except (SignInError, Refused) as failure:
        return f"Front Desk: {failure}"
    host.sessions.belong_to(agent)
    print(f"Signed in to {address} as {agent}. Sessions already open join it when their next turn begins.")
    return None


def disconnect(asked: Namespace) -> str | None:
    try:
        Host(asked.data).desk.signin.disconnect()
    except SignInError as failure:
        return f"Front Desk: signed out here, but the approval may still stand: {failure}. The desk's own page withdraws it."
    print("Signed out. The approval is withdrawn.")
    return None


def journal(asked: Namespace) -> str | None:
    since = datetime.now(UTC) - timedelta(hours=asked.hours)
    try:
        entries = journal_.entries(Host(asked.data), since)
    except (SignInError, Refused) as failure:
        return f"Front Desk: {failure}"
    for entry in entries:
        print(f"{moments.when(entry)}, {entry['channel']} message {entry['n']}:\n{entry['text']}\n")
    return None
