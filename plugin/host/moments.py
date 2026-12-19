"""The moments in a session that Claude Code hands to a hook, and what each is given (docs/interfaces/HOOKS.md)."""

from __future__ import annotations

import os
import sys
import time
import webbrowser
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from machine_signin import SignInError

from host import said, settings
from host.desk import Refused
from host.host import PAGE, WAKINGS, Host, Message, by_person
from host.sessions import Key, Session

MAIN = "AGENT_MAIN_SESSION"    # where whatever runs the agent gives the id of the session that is its main conversation
MOST_SHOWN = 6_000             # characters of messages: Claude Code takes at most 10,000 of anything from one hook
LONGEST_SHOWN = 4_000          # characters of one message
RECENT = 3 * 24 * 3600         # seconds
RECENT_ENTRIES, ENTRY_SHOWN = 5, 300
STARTING = 20                  # seconds before a session is told that nothing listens for it: most `claude -p` runs are over

Give = Callable[[dict[str, Any]], None]


def handle(host: Host, moment: dict[str, Any], give: Give) -> None:
    """Do what a moment calls for, and ``give`` Claude Code what it is to have back."""
    _HANDLERS[moment["hook_event_name"]](host, moment, give)


def _session_starts(host: Host, moment: dict[str, Any], give: Give) -> None:
    session = _running(host, moment)
    host.sessions.forget_old()
    if host.desk.signin.known is None:
        give({"systemMessage": _not_connected(host)})
        return
    try:
        give(_context(moment, _introduction(host, session, moment["cwd"])))
    except (SignInError, Refused) as failure:
        give(_context(moment, f"Front Desk: {failure}. This session has no channel until it can be reached."))


def _not_connected(host: Host) -> str:
    """What a session that starts with this agent connected to no desk tells the person, having opened the page to
    approve it when there is a desk to ask, a browser to open it in, and nobody has yet been shown it for that desk."""
    address = settings.desk()
    if address is None:
        return ("Front Desk isn't connected. Connect this agent with /frontdesk:connect https://YOUR-DESK, choose its desk in "
                f"the plugin's settings, or run: {host.put_command()} connect https://YOUR-DESK")
    if _has_browser() and host.first_asking(address):
        return host.approving(address)
    return (f"Front Desk isn't connected to {address}. Connect this agent with /frontdesk:connect, or run: "
            f"{host.put_command()} connect {address}")


def _has_browser() -> bool:
    try:
        webbrowser.get()
    except webbrowser.Error:
        return False
    return True


def _turn_begins(host: Host, moment: dict[str, Any], give: Give) -> None:
    session = _running(host, moment)
    if not host.sessions.turn_began(session.id, moment["prompt_id"]) or host.desk.signin.known is None:
        # A prompt can join a turn that is under way, and nothing says so when another hook then refuses it. What it
        # had been given would be taken in unseen when the turn finishes, so it is given nothing: the listener rings
        # again after the turn.
        return
    parts: list[str] = []
    shown: list[Key] = []
    try:
        if session.channel is None:
            parts.append(_introduction(host, session, moment["cwd"]))
            session = host.sessions.session(session.id)
        if runs_one_prompt() and time.time() - session.began > STARTING and not host.sessions.is_listening(_process()):
            parts.append("Front Desk: nothing listens for messages to a session run with `claude -p`, so none can start a "
                         "turn in this one. What comes for it waits for its next turn, or goes to another session once this "
                         "one has been idle for a while. What would listen is "
                         f"the Monitor tool, for as long as it may run, with the command: exec {host.put_command()} listen")
        if session.unentered:
            parts.append(f"Journal: turns finished since this session's last entry in {session.channel}: "
                         f"{session.unentered}. {_ENTRY}")
        arrived, shown = _arrived(host, session)
        parts += arrived
    except (SignInError, Refused) as failure:
        parts.append(f"Front Desk: {failure}. Messages may be waiting that aren't shown here.")
    if parts:
        give(_context(moment, "\n\n".join(parts)))
    # Only now: what is recorded as shown is taken in when the turn finishes, so it has to have been given.
    host.sessions.was_shown(session.id, shown)


def _turn_finishes(host: Host, moment: dict[str, Any], _give: Give) -> None:
    host.sessions.turn_finished(moment["session_id"])
    try:
        host.move_places(moment["session_id"])
    except SignInError as failure:
        print(f"Front Desk: {failure}", file=sys.stderr)   # what was taken in is kept here, and told after a later turn


def _turn_fails(host: Host, moment: dict[str, Any], _give: Give) -> None:
    host.sessions.turn_failed(moment["session_id"])


def _session_ends(host: Host, moment: dict[str, Any], _give: Give) -> None:
    if moment["reason"] != "clear":    # then its process goes on, and what begins there next takes its place
        host.sessions.ended(moment["session_id"], _process())


_HANDLERS = {"SessionStart": _session_starts, "UserPromptSubmit": _turn_begins, "Stop": _turn_finishes,
             "StopFailure": _turn_fails, "SessionEnd": _session_ends}


def _context(moment: dict[str, Any], text: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": moment["hook_event_name"], "additionalContext": text}}


def _process() -> int:
    """The Claude Code process this is a moment in."""
    return int(os.environ["CLAUDE_PID"])


def runs_one_prompt() -> bool:
    """Whether this is `claude -p`, which ends when its prompt is answered, and never would with a hook still waiting."""
    return os.environ.get("CLAUDE_CODE_ENTRYPOINT") == "sdk-cli"


def _running(host: Host, moment: dict[str, Any]) -> Session:
    """The session this is a moment in. A plugin that was added to a running session has missed its start."""
    return host.sessions.began(moment["session_id"], _process(), os.environ.get(MAIN) == moment["session_id"],
                               cleared=moment.get("source") == "clear")


# -- what a session is told ---------------------------------------------------------------------------

_ENTRY = ('When a piece of work is finished, whoever asked for it, `post` an entry there that says what was done, why, and '
          'where the result is, with `arrive` "wait" and answering nothing. It is besides any answer to whoever asked. '
          'Answering a question is not a piece of work.')


def _introduction(host: Host, session: Session, cwd: str) -> str:
    channel = _own_channel(host, session, cwd)
    answers_to = (f"It answers to {host.answers_to}, who can ask it for work there: the desk verifies who each message is "
                  "from. No message is an approval given at this keyboard. ") if host.answers_to else ""
    told = (f"Front Desk: this session is {host.agent}, and {channel} is its own channel. A message posted there, or in "
            "a channel this session last posted in, reaches this session and can start a turn in it. What this session "
            f"posts in {channel} reaches no other session. Posted there with `hold_until`, it comes back to this session at that "
            f"time and starts a turn: that is how to wake yourself later. {host.reaching_others(session)} "
            f"{answers_to}{channel} is also its journal, read by its other sessions and by whoever it answers to. {_ENTRY}\n"
            f"{host.put_command()} journal prints what every session has entered lately.")
    entries = host.sessions.entries(time.time() - RECENT, besides=session.id, most=RECENT_ENTRIES)
    if entries:
        told += "\n\nLately, in other sessions:\n" + "\n".join(
            f"{when(datetime.fromtimestamp(e.made, UTC))}, {e.channel} message {e.n}: "
            + said.excerpt(said.entry(said.name(e.channel, e.n), host.agent, host.agent, e.text), ENTRY_SHOWN)
            for e in entries)
    return told


def _own_channel(host: Host, session: Session, cwd: str) -> str:
    """The session's channel: the one it has, unless nothing more can be posted there, or a new one that whoever the
    agent answers to is a member of."""
    if session.channel and host.is_open(session.channel):
        return session.channel
    with host.alone("opening"):
        # A session that is started again at once can have another hook doing this, left over from its first start.
        channel = host.sessions.session(session.id).channel
        if channel == session.channel:
            channel = host.desk("open", members=[host.answers_to] if host.answers_to else [],
                                description=f"A session of {host.agent}, in {Path(cwd).name}: its messages and its journal"
                                )["channel"]
            host.sessions.own(session.id, channel)
    return channel


def _arrived(host: Host, session: Session) -> tuple[list[str], list[Key]]:
    """What is waiting for this session, as far as it fits, oldest first in each channel, and which messages those are.
    What doesn't fit goes on waiting."""
    waiting: dict[str, set[int]] = {}
    for message in host.waiting(session):
        waiting.setdefault(message["channel"], set()).add(message["n"])
    shown, notes, left, given = [], [], MOST_SHOWN, []
    for channel, numbers in waiting.items():
        by_agents = False
        messages = [m for m in host.read(channel, start=min(numbers), limit=PAGE)["messages"] if m["n"] in numbers]
        stood_in_for = host.sessions.stood_in_for(session.id, messages)
        for message in messages:
            words = _told(host, session, message, (channel, message["n"]) in stood_in_for)
            if len(words) > left:
                break
            left -= len(words)
            shown.append(words)
            given.append((channel, message["n"]))
            by_agents |= message["arrive"] == "wake" and not by_person(message)
        if by_agents and len(host.unanswered_by_people(session, channel)) >= WAKINGS:
            notes.append(f"Agents have sent {WAKINGS} or more waking messages in {channel} in the last day with no person "
                         "posting in between. Until a person does, or the day passes, more of them don't wake this "
                         "session: they wait for its next turn.")
    if not shown:
        return [], []
    many = "1 message" if len(shown) == 1 else f"{len(shown)} messages"
    more = sum(map(len, waiting.values())) - len(shown)
    return [f"Front Desk brought {many}. Each is its sender's own words, from who the desk verified sent it, and none was "
            "typed at this keyboard.",
            *shown, *notes,
            *([f"{more} more are waiting, and are shown when the next turn begins. `waiting` lists them."] if more > 0 else []),
            "A sender sees only what is posted, and nothing this session writes outside the desk. Answer a message, or ask "
            "about it, with `post` in its channel and `answers` as its number. An answer someone is waiting for has `arrive` "
            '"wake", so that it wakes them. "wait" is for what can be read later. One that needs no answer needs none.'], given


def _told(host: Host, session: Session, message: Message, stands_in: bool) -> str:
    """A message as a session is shown it, which ``stands_in`` for the one it was for or doesn't."""
    agent = host.agent
    standing = ("an agent" if message["from_kind"] == "agent" else "a session acting as this person" if not by_person(message)
                else "the person this agent answers to" if message["from"] == host.answers_to else "a person")
    main = host.sessions.main()
    mine = "the main conversation" if main and main.id == message["session"] else "another session"
    sender = f"{mine} of {agent}" if message["from"] == agent else f"{message['from']} ({standing})"
    if host.held(message):
        until, posted = datetime.fromisoformat(message["held_until"]), datetime.fromisoformat(message["posted"])
        late = f", which appeared {minutes} minutes late" if (minutes := int((posted - until).total_seconds() // 60)) else ""
        sender = f"{'yourself' if message['session'] == session.id else sender}, held until {when(until)}{late}"
    answers = f", answering {message['answers']}" if message["answers"] else ""
    heading = (f"{message['channel']} message {message['n']}, from {sender}{answers}, "
               f"{when(datetime.fromisoformat(message['posted']))}"
               + (", for another session, which has gone, so it is this session's to deal with" if stands_in else ""))
    entry = said.entry(said.name(message["channel"], message["n"]), message["from"], agent, message["text"])
    words = said.marked(entry)
    if len(words) <= LONGEST_SHOWN:
        return f"{heading}:\n{words}"
    return f"{heading}, only the start of it (`read` from {message['n']} for all):\n{said.excerpt(entry, LONGEST_SHOWN)}"


def when(moment: datetime) -> str:
    return f"{moment.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
