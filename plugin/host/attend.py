"""Attending to chats: each channel that a connector carries from a chat gets a session of its own, in the background, and
a message for one that isn't running brings it back.

Claude Code's supervisor runs those sessions, and may stop one that is idle. Nothing here keeps them going: an idle one
costs nothing until somebody writes. Only one of these runs for an agent on a machine, and only one machine should, or
each would start a session for the same chat.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import IO, Any

from machine_signin import SignInError

from host.desk import Refused
from host.host import PAGE, Host
from host.running import ATTENDANT

LOOK_EVERY = 5                           # seconds
RETRY_FIRST, RETRY_LONGEST = 10, 600     # seconds before a session that didn't start is tried again: doubling, and the most
GIVES_UP = 3                             # times a session can fail to come back before another takes its place
LETS_GO = 3600                           # seconds of starting nothing before messages stop waiting for chats' sessions
STARTING = 60                            # seconds Claude Code has to start one, and then for it to be here

_READY = ("Front Desk started this session for a conversation in {service}: {channel}, {description}. You are this agent in "
          "that chat. What people write there starts a turn here and is shown to you as it does. They see what you `post` "
          "in {channel}, and nothing else you write. Keep posts as short as a chat's, with its formatting: *bold*, _italic_, "
          "`code` and <https://example.com|a link>. If something will take a while, post that you are on it first. Nobody "
          "reads this window, so ask in the chat and not here. There is nothing to do or post yet: end this turn.")
_BACK = "Front Desk: there is something new for this session in {channel}."


class NotStarted(Exception):
    """Claude Code couldn't start a session."""


class Attendant:
    def __init__(self, host: Host, directory: Path, options: list[str]) -> None:
        self.host, self.directory, self.options = host, directory, options
        self._failed: dict[str, tuple[int, float]] = {}    # by channel: how many times running, and when to try again
        self._starting: dict[str, float] = {}              # by session: until when it may not be here yet
        self._since: float | None = None                   # since when sessions have failed to start
        self._held: IO | None = None

    def run(self) -> None:
        self._held = self.host.sessions.running.beside(*ATTENDANT)
        if self._held is None:
            sys.exit("Front Desk: something attends to this agent's chats already")
        told = None
        while True:
            try:
                self._look()
                told = None
            except (SignInError, Refused) as failure:
                if str(failure) != told:
                    _say(told := str(failure))
            self._answer_for_chats()
            time.sleep(LOOK_EVERY)

    def _answer_for_chats(self) -> None:
        """Messages wait for the sessions of chats only while this can start them. When it can't for long, they go where any
        other would."""
        if self._since is None:
            self._held = self._held or self.host.sessions.running.beside(*ATTENDANT)
        elif self._held and time.time() - self._since > LETS_GO:
            self._held.close()
            self._held = None

    def _look(self) -> None:
        sessions, agent = self.host.sessions, self.host.agent
        chats = {c["id"]: c for c in self.host.desk("find", name=agent)["your_channels"]
                 if c.get("carried_by") and agent in c["members"] and not c["closed"]}
        for channel in sessions.attached().keys() - chats.keys():
            sessions.drop(channel)
        for channel in chats.keys() - sessions.attached().keys():
            self._try(channel, lambda: self._start(chats[channel]))
        waiting = [m for m in self.host.desk("waiting", session="attendant", limit=PAGE)["messages"]
                   if m["arrive"] == "wake" and self.host.is_for_agent(m)]
        self._starting = {session: until for session, until in self._starting.items() if not sessions.is_running(session)}
        for session, channel in sessions.to_bring_back(waiting).items():
            if time.time() > self._starting.get(session, 0) and not sessions.is_running(session):
                self._try(channel, lambda: self._bring_back(session, channel))

    def _try(self, channel: str, start: Any) -> None:
        times, again = self._failed.get(channel, (0, 0.0))
        if time.time() < again:
            return
        try:
            start()
        except NotStarted as failure:
            wait = min(RETRY_FIRST * 2**times, RETRY_LONGEST)
            self._failed[channel] = times + 1, time.time() + wait
            self._since = self._since or time.time()
            _say(f"no session for {channel}, trying again in {wait} s: {failure}")
            if times + 1 == GIVES_UP and channel in self.host.sessions.attached():
                _say(f"the session of {channel} can't be brought back, so another takes its place")
                self.host.sessions.drop(channel)
        else:
            self._failed.pop(channel, None)
            self._since = None

    def _start(self, chat: dict[str, Any]) -> None:
        # Its id is Claude Code's to choose, so it has the channel only once it has started. Until then a message waits.
        session = self._claude("--name", chat["description"], *self.options, "--", _READY.format(
            service=chat["carried_by"].replace("-", " ").title(), channel=chat["id"], description=chat["description"]))
        self.host.sessions.attach(chat["id"], session)
        _say(f"started session {session} for {chat['id']}, {chat['description']}")

    def _bring_back(self, session: str, channel: str) -> None:
        # Claude Code makes a copy of a session that is running when it is asked to resume it.
        if any(s.get("sessionId") == session and s.get("pid") for s in self._known()):
            return
        self._claude("--resume", session, "--", _BACK.format(channel=channel))
        _say(f"brought back session {session} for {channel}")

    def _claude(self, *arguments: str) -> str:
        """Have Claude Code run a session in the background. Returns its id."""
        said = re.sub(r"\x1b\[[0-9;]*m", "", self._run("--bg", *arguments))
        started = re.search(r"^backgrounded · (\w+)", said, re.MULTILINE)
        session = started and next((s["sessionId"] for s in self._known() if s.get("id") == started[1]), None)
        if not session:
            raise NotStarted(f"Claude Code didn't say which session it started: {said.strip()}")
        self._starting[session] = time.time() + STARTING
        return session

    def _known(self) -> list[dict[str, Any]]:
        try:
            return json.loads(self._run("agents", "--json", "--all"))
        except ValueError as failure:
            raise NotStarted("Claude Code's list of sessions made no sense") from failure

    def _run(self, *arguments: str) -> str:
        try:
            return subprocess.run(["claude", *arguments], cwd=self.directory, stdin=subprocess.DEVNULL, capture_output=True,
                                  text=True, timeout=STARTING, check=True).stdout
        except subprocess.CalledProcessError as failure:
            raise NotStarted((failure.stderr or failure.stdout).strip()) from failure
        except (OSError, subprocess.TimeoutExpired) as failure:
            raise NotStarted(str(failure)) from failure


def _say(what: object) -> None:
    print(f"Front Desk: {what}", file=sys.stderr, flush=True)
