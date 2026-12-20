"""What each command does. Every one is for the agent whose data directory it is given."""

from __future__ import annotations

import json
import os
import sys
import time
from argparse import Namespace
from datetime import UTC, datetime

from machine_signin import SignInError

from host import moments, settings
from host import tools as tools_
from host.attend import Attendant
from host.desk import Refused
from host.host import Host
from host.listen import Listener

APPROVAL = 900   # seconds a person has to approve


def hook(asked: Namespace) -> None:
    moments.handle(Host(asked.data), json.load(sys.stdin), lambda given: print(json.dumps(given), flush=True))


def tools(asked: Namespace) -> None:
    tools_.serve(Host(asked.data), os.getppid())


def wake(asked: Namespace) -> None:
    """Claude Code starts a turn when a hook that it runs in the background ends with 2, and shows it what the hook said."""
    def ring(line: str) -> None:
        print(line, file=sys.stderr, flush=True)
        sys.exit(2)

    if not moments.runs_one_prompt():
        Listener(Host(asked.data), int(os.environ["CLAUDE_PID"]), ring).run(unless_another_does=True)


def listen(asked: Namespace) -> None:
    def say(line: str) -> None:
        try:
            print(line, flush=True)
        except BrokenPipeError:
            sys.exit("nothing reads what this prints any more")

    Listener(Host(asked.data), int(os.environ["CLAUDE_PID"]), say).run()


def attend(asked: Namespace) -> None:
    Attendant(Host(asked.data), asked.directory, asked.claude).run()


def connect(asked: Namespace) -> str | None:
    host = Host(asked.data)
    address = (asked.address or settings.desk() or (host.desk.signin.known or {}).get("url") or "").rstrip("/")
    if not address:
        return ("Front Desk: say which desk to connect to, such as https://desk.example.com, or choose one in the plugin's "
                "settings.")
    if asked.detach:
        print(host.approving(address))
        return None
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


def journal(asked: Namespace) -> None:
    for entry in Host(asked.data).sessions.entries(time.time() - asked.hours * 3600):
        print(f"{moments.when(datetime.fromtimestamp(entry.made, UTC))}, {entry.channel} message {entry.n}:\n{entry.text}\n")
