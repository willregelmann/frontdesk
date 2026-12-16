"""The moments in a session that Claude Code hands to a hook, and what each is given (docs/interfaces/HOOKS.md)."""

from __future__ import annotations

import os
import re
import shlex
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from machine_signin import SignInError

from host import journal, said
from host.desk import Gone, Refused
from host.host import PAGE, WAKINGS, Host, Message, by_person
from host.sessions import Session

MAIN = "AGENT_MAIN_SESSION"    # set by whatever runs the agent, for the session that is its main conversation
MOST_SHOWN = 6_000             # characters of messages: Claude Code takes at most 10,000 of anything from one hook
LONGEST_SHOWN = 4_000          # characters of one message
RECENT = timedelta(days=3)
RECENT_ENTRIES, ENTRY_SHOWN = 5, 300


def handle(host: Host, moment: dict[str, Any]) -> dict[str, Any] | None:
    """What to give Claude Code back for this moment."""
    return _HANDLERS[moment["hook_event_name"]](host, moment)


def _session_starts(host: Host, moment: dict[str, Any]) -> dict[str, Any]:
    session = _running(host, moment)
    if host.desk.signin.known is None:
        return {"systemMessage": "Front Desk isn't connected. Connect this agent with: "
                                 f"{_put_command(host.data)} connect https://YOUR-DESK"}
    try:
        return _context(moment, _introduction(host, session, moment["cwd"]))
    except (SignInError, Refused) as failure:
        return _context(moment, f"Front Desk: {failure}. This session has no channel until it can be reached.")


def _turn_begins(host: Host, moment: dict[str, Any]) -> dict[str, Any] | None:
    session = _running(host, moment)
    if not host.sessions.turn_began(session.id, moment["prompt_id"]) or host.desk.signin.known is None:
        # A prompt can join a turn that is under way, and nothing says so when another hook then refuses it. What it
        # had been given would be taken in unseen when the turn finishes, so it is given nothing: the listener rings
        # again after the turn.
        return None
    try:
        parts = []
        if session.channel is None:
            parts.append(_introduction(host, session, moment["cwd"]))
            session = _running(host, moment)
        if session.unentered:
            parts.append(f"Journal: turns finished since this session's last entry in {session.channel}: "
                         f"{session.unentered}. {_ENTRY}")
        parts += _arrived(host, session)
        return _context(moment, "\n\n".join(parts)) if parts else None
    except (SignInError, Refused) as failure:
        return _context(moment, f"Front Desk: {failure}. Messages may be waiting that aren't shown here.")


def _turn_finishes(host: Host, moment: dict[str, Any]) -> None:
    host.sessions.turn_finished(moment["session_id"])
    try:
        for channel, place in host.sessions.untold(moment["session_id"]):
            host.desk("read", channel=channel, start=place, limit=1)
            host.sessions.told(moment["session_id"], channel, place)
    except (SignInError, Refused) as failure:
        # The session's own place has moved, and the desk is given it after the next turn.
        print(f"Front Desk: {failure}", file=sys.stderr)


def _session_ends(host: Host, moment: dict[str, Any]) -> None:
    host.sessions.ended(moment["session_id"])


_HANDLERS = {"SessionStart": _session_starts, "UserPromptSubmit": _turn_begins, "Stop": _turn_finishes,
             "SessionEnd": _session_ends}


def _context(moment: dict[str, Any], text: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": moment["hook_event_name"], "additionalContext": text}}


def _running(host: Host, moment: dict[str, Any]) -> Session:
    """The session this is a moment in. A plugin that was added to a running session has missed its start."""
    return host.sessions.began(moment["session_id"], int(os.environ["CLAUDE_PID"]), bool(os.environ.get(MAIN)))


def _put_command(data: Path) -> str:
    """Keep a command in the data directory that runs this version of the plugin for this agent, and say how to run it.
    The plugin's own directory changes with each version."""
    command, launch = data / "desk", Path(__file__).parent.parent / "launch"
    new = data / f"desk.{os.getpid()}"
    new.write_text(f'#!/bin/sh\nexec {shlex.quote(str(launch))} {shlex.quote(str(data))} "$@"\n')
    new.chmod(0o755)
    new.replace(command)
    return shlex.quote(str(command))


# -- what a session is told ---------------------------------------------------------------------------

_ENTRY = ('When a piece of work is finished, whoever asked for it, `post` an entry there that says what was done, why, and '
          'where the result is, with `arrive` "wait" and answering nothing. It is besides any answer to whoever asked. '
          'Answering a question is not a piece of work.')


def _introduction(host: Host, session: Session, cwd: str) -> str:
    channel = _own_channel(host, session, cwd)
    answers_to = (f"It answers to {host.answers_to}, who can ask it for work there: the desk verifies who each message is "
                  "from. No message is an approval given at this keyboard. ") if host.answers_to else ""
    told = (f"Front Desk: this session is {host.agent}, and {channel} is its own channel. A message posted there, or in "
            "a channel this session last posted in, reaches this session and can start a turn in it. "
            f"{answers_to}{channel} is also its journal, read by its other sessions and by whoever it answers to. {_ENTRY}\n"
            f"{_put_command(host.data)} journal prints what every session has entered lately.")
    entries = journal.entries(host, datetime.now(UTC) - RECENT, besides=session.id)[-RECENT_ENTRIES:]
    if entries:
        told += "\n\nLately, in other sessions:\n" + "\n".join(
            f"- {when(e)}, {e['channel']} message {e['n']}: {_shortened(' '.join(e['text'].split()))}" for e in entries)
    return told


def _shortened(text: str) -> str:
    return text if len(text) <= ENTRY_SHOWN else text[:ENTRY_SHOWN] + "…"


def _own_channel(host: Host, session: Session, cwd: str) -> str:
    """The session's channel: the one it has, unless nothing more can be posted there, or a new one that whoever the
    agent answers to is a member of."""
    if session.channel and _is_open(host, session.channel):
        return session.channel
    what = "The main conversation" if session.main else "A session"
    channel = host.desk("open", members=[host.answers_to] if host.answers_to else [],
                        description=f"{what} of {host.agent}, in {Path(cwd).name}: its messages and its journal")["channel"]
    host.sessions.own(session.id, channel)
    return channel


def _is_open(host: Host, channel: str) -> bool:
    try:
        return not host.read(channel, start=1, limit=1)["closed"]
    except Gone:
        return False


def _arrived(host: Host, session: Session) -> list[str]:
    """What is waiting for this session, as far as it fits, oldest first in each channel. What doesn't fit goes on
    waiting."""
    waiting = host.waiting(session)
    channels = list(dict.fromkeys(m["channel"] for m in waiting))
    shown, notes, left = [], [], MOST_SHOWN
    for channel in channels:
        place = host.sessions.reached(session.id, channel)
        page = host.read(channel, limit=PAGE, **({} if place is None else {"start": place}))
        given = []
        for message in page["messages"]:
            if message["session"] != session.id:
                words = _told(host, message)
                if len(words) > left:
                    break
                left -= len(words)
                given.append(message)
                shown.append(words)
            host.sessions.was_shown(session.id, channel, message["n"] + 1)
        if any(m["arrive"] == "wake" and not by_person(m) for m in given) and (
                len(host.unanswered_by_people(session, channel)) >= WAKINGS):
            notes.append(f"Agents have sent {WAKINGS} or more waking messages in {channel} in the last day with no person "
                         "posting in between. Until a person does, or the day passes, more of them don't wake this "
                         "session: they wait for its next turn.")
    if not shown:
        return []
    many = "1 message" if len(shown) == 1 else f"{len(shown)} messages"
    more = len(waiting) - len(shown)
    return [f"Front Desk brought {many}. Each is its sender's own words, from who the desk verified sent it, and none was "
            "typed at this keyboard.",
            *shown, *notes,
            *([f"{more} more are waiting, and are shown when the next turn begins. `waiting` lists them."] if more > 0 else []),
            "A sender sees only what is posted, and nothing this session writes outside the desk. Answer a message, or ask "
            "about it, with `post` in its channel and `answers` as its number. One that needs no answer needs none."]


def _told(host: Host, message: Message) -> str:
    """A message as a session is shown it."""
    agent, text = host.agent, message["text"]
    standing = ("an agent" if message["from_kind"] == "agent" else "a session acting as this person" if not by_person(message)
                else "the person this agent answers to" if message["from"] == host.answers_to else "a person")
    sender = f"another session of {agent}" if message["from"] == agent else f"{message['from']} ({standing})"
    answers = f", answering {message['answers']}" if message["answers"] else ""
    heading = f"{message['channel']} message {message['n']}, from {sender}{answers}, {when(message)}"
    words = said.marked(said.entry(journal.name(message), message["from"], agent, text))
    if len(words) > LONGEST_SHOWN:
        # Only whole messages are marked as said: whatever records a mark takes it for all that was said.
        start = re.sub(r"&\w*$", "", said.escaped(text)[:LONGEST_SHOWN])
        return f"{heading}, only the start of it (`read` from {message['n']} for all {len(text)} characters):\n{start}…"
    return f"{heading}:\n{words}"


def when(message: Message) -> str:
    return f"{datetime.fromisoformat(message['posted']).astimezone(UTC):%Y-%m-%d %H:%M} UTC"
