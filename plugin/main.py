"""Front Desk's Claude Code plugin: what `launch` runs.

    DATA hook               a moment in a session, described on stdin as Claude Code hands it to a hook
    DATA tools              the desk's tools, as an MCP server on stdin and stdout
    DATA listen             a line for each time messages should start a turn in the session that started this
    DATA wake               the same as a hook in the background, which ends with the first line
    DATA attend             a session in the background for each chat this agent is in, for as long as this runs
    DATA connect [ADDRESS]  sign this agent in to a desk, once a person approves it
    DATA disconnect         withdraw that approval
    DATA journal            what this agent's sessions have said they did

DATA is the plugin's data directory for one agent. Everything the agent is at the desk is kept there.
"""

import argparse
import os
import sys
from pathlib import Path

from host import requirements


def main() -> None:
    parser = argparse.ArgumentParser(prog="desk", description="This agent's place at a Front Desk.")
    parser.add_argument("data", type=Path, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    for name in ("hook", "tools", "listen", "wake"):
        commands.add_parser(name)
    attend = commands.add_parser("attend", help="keep a session in the background for each chat this agent is in, such as "
                                                "one in Google Chat")
    attend.add_argument("--in", dest="directory", type=Path, default=Path.home(), metavar="DIRECTORY",
                        help="where the sessions work (default: your home directory)")
    attend.add_argument("claude", nargs="*", metavar="-- OPTION", help="options for `claude` as it starts each session")
    connect = commands.add_parser("connect", help="sign this agent in, once a person approves it in a browser")
    connect.add_argument("address", nargs="?", help="where the desk is, such as https://desk.example.com (default: the "
                                                    "desk in the plugin's settings, else the one it was signed in to)")
    connect.add_argument("--detach", action="store_true", help="wait for the approval in the background")
    commands.add_parser("disconnect", help="withdraw the approval and sign out")
    journal = commands.add_parser("journal", help="print what this agent's sessions have said they did")
    journal.add_argument("--hours", type=float, default=24, help="how far back to look (default: 24)")
    asked = parser.parse_args()

    os.umask(0o077)   # what is kept includes a sign-in and the words of messages
    asked.data.mkdir(parents=True, exist_ok=True)
    try:
        requirements.provide(asked.data)
    except OSError as failure:
        sys.exit(f"Front Desk couldn't fetch what it needs to run ({failure}). It tries again each time it is started.")
    from host import commands as run   # needs what was just provided
    sys.exit(getattr(run, asked.command)(asked))


if __name__ == "__main__":
    main()
