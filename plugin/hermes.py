"""Hermes as a host (docs/interfaces/HOOKS.md): the gateway is always running, so a message can start a turn at any time.

Each channel is a conversation of its own on a Hermes platform called `frontdesk`. What the agent says at the end of a
turn there is posted in the channel, as the answer to the last message the turn was shown. A message that answers what
the agent posted from the conversation of another channel starts a turn in that one instead. One never does in a
conversation on another platform, such as Google Chat: what the agent then said would go to whoever is there.

Nothing is kept here about what was taken in: the desk's own place in each channel is moved once a turn has finished,
so a gateway that restarts is shown again whatever it hadn't finished with.

The agent is signed in, once, with `launch DATA connect ADDRESS`, where DATA is `frontdesk` in its Hermes home.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gateway.config import HomeChannel, Platform
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType, ProcessingOutcome
from gateway.session_context import get_session_env
from gateway.wake import admit_internal_event
from hermes_constants import get_hermes_home

log = logging.getLogger(__name__)

NAME = "frontdesk"
LOOK_EVERY, LOOK_SELDOM = 3, 300   # seconds between looks: while the desk answers, and the most while it doesn't
LONGEST = 3 * 3600                 # seconds a turn may stay open before it counts as dropped and is shown again
AGAIN, AGAIN_MOST = 60, 3600       # seconds before what a failed turn was shown starts another, doubling up to the most
HOME = "answers-to"                # where Hermes sends what nobody asked for: to the person the agent answers to
HINT = ("This conversation is a Front Desk channel. Your final reply is posted there for its members, as an answer to the "
        "last message you were shown. Reply with exactly [SILENT] to post nothing, such as when an exchange with another "
        "agent is finished.")


def data() -> Path:
    """Where what makes this profile's agent itself at the desk is kept."""
    return Path(get_hermes_home()) / NAME


def _host():
    if str(Path(__file__).parent) not in sys.path:
        sys.path.append(str(Path(__file__).parent))
    from host import requirements
    data().mkdir(parents=True, exist_ok=True)
    data().chmod(0o700)
    requirements.provide(data())
    from host.host import Host
    return Host(data())


def signed_in(_config: Any = None) -> bool:
    return (data() / "signin.json").exists()


@dataclass
class Turn:
    """Messages one conversation is to be shown in one turn."""
    channel: str
    messages: list[dict[str, Any]]
    chat: str                      # the channel whose conversation takes it: usually the same one
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    completed: bool = False        # until it has, what Hermes says in the agent's place isn't an answer
    succeeded: bool = False

    @property
    def last(self) -> int:
        return self.messages[-1]["n"]


class FrontDesk(BasePlatformAdapter):
    def __init__(self, config: Any) -> None:
        super().__init__(config=config, platform=Platform(NAME))
        config.home_channel = config.home_channel or HomeChannel(platform=self.platform, chat_id=HOME,
                                                                 name="The person this agent answers to")
        config.gateway_restart_notification = False
        config.typing_indicator = False
        self.host = _host()
        self.turns: dict[str, Turn] = {}                       # the one under way for each channel
        self._again: dict[str, tuple[float, float]] = {}       # when to try a channel again after a failure, and the wait
        self._work: set[asyncio.Task] = set()

    @property
    def name(self) -> str:
        return "Front Desk"

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        from host.desk import Refused
        from machine_signin import NotSignedIn, SignInError
        try:
            me = await asyncio.to_thread(lambda: self.host.agent)
        except NotSignedIn as refusal:
            self._set_fatal_error("not_signed_in", str(refusal), retryable=False)
            return False
        except (SignInError, Refused) as failure:
            self._set_fatal_error("connect_failed", str(failure), retryable=True)
            return False
        self._loop = asyncio.get_running_loop()
        _LIVE[str(self.host.data)] = self
        self._mark_connected()
        self._start(self._look_on())
        log.info("Front Desk: here as %s", me)
        return True

    async def disconnect(self) -> None:
        _LIVE.pop(str(self.host.data), None)
        self._mark_disconnected()
        for task in self._work:
            task.cancel()
        await asyncio.gather(*self._work, return_exceptions=True)

    def _start(self, work: Any) -> None:
        task = asyncio.create_task(work)
        self._work.add(task)
        task.add_done_callback(self._work.discard)

    # -- what arrives ---------------------------------------------------------------------------------

    async def _look_on(self) -> None:
        from machine_signin import NotSignedIn
        wait = LOOK_EVERY
        while True:
            try:
                await self._look()
                wait = LOOK_EVERY
            except NotSignedIn as refusal:
                self._set_fatal_error("not_signed_in", f"{refusal}. A person has to approve this agent again",
                                      retryable=False)
                await self._notify_fatal_error()
                return
            except Exception as failure:
                wait = min(wait * 2, LOOK_SELDOM)
                log.warning("Front Desk: looking again in %ss (%s: %s)", wait, type(failure).__name__, failure)
            await asyncio.sleep(wait)

    async def _look(self) -> None:
        waiting = (await asyncio.to_thread(self.host.desk, "waiting", limit=200))["messages"]
        now = asyncio.get_running_loop().time()
        for channel in dict.fromkeys(m["channel"] for m in reversed(waiting)):
            if channel in self.turns or now < self._again.get(channel, (0, 0))[0]:
                continue
            turn = await asyncio.to_thread(self._next_turn, channel)
            if turn and not self._turn_in(turn.chat):
                self.turns[channel] = turn
                self._start(self._take_turn(turn))

    def _next_turn(self, channel: str) -> Turn | None:
        """The turn that what is waiting in a channel starts, if any of it should: the messages from the first not taken
        in, for as long as they are for one conversation."""
        from host.host import by_person
        messages = [m for m in self.host.read(channel)["messages"] if m["from"] != self.host.agent or self.host.held(m)]
        waking = [m for m in messages if m["arrive"] == "wake" and self.host.is_for_agent(m)]
        if not any(by_person(m) or self.host.held(m) for m in waking):
            allowed = self._wakings(channel) if waking else []
            if not any(m["n"] in allowed for m in waking):
                return None
        chat = self._chat_for(messages[0])
        ours = []
        for message in messages:
            if self._chat_for(message) != chat:
                break
            ours.append(message)
        return Turn(channel, ours, chat)

    def _wakings(self, channel: str) -> list[int]:
        """The messages from agents that may start a turn, as many as the Claude Code host allows."""
        from host.host import SPELL, WAKINGS, by_person
        wakings: list[int] = []
        for message in self.host.read_all(channel, since=datetime.now(UTC) - SPELL):
            if by_person(message):
                wakings = []
            elif message["arrive"] == "wake" and message["from"] != self.host.agent and self.host.is_for_agent(message):
                wakings.append(message["n"])
        return wakings[:WAKINGS]

    def _turn_in(self, chat: str) -> Turn | None:
        return next((turn for turn in self.turns.values() if turn.chat == chat), None)

    def _chat_for(self, message: dict[str, Any]) -> str:
        """The channel whose conversation a message is for: the one that posted what it answers, or that held it until now."""
        from gateway.run import _gateway_runner_ref
        channel, asked = message["channel"], message
        if not self.host.held(message):
            if message["answers"] is None:
                return channel
            asked = self.host.read(channel, start=message["answers"], limit=1)["messages"][0]
        runner = _gateway_runner_ref()
        if asked["from"] != self.host.agent or not asked["session"] or runner is None:
            return channel
        return next((e.origin.chat_id for e in runner.session_store.list_sessions() if e.session_id == asked["session"]
                     and e.origin is not None and e.origin.platform == self.platform), channel)

    async def _take_turn(self, turn: Turn) -> None:
        channel = turn.channel
        try:
            first = turn.messages[0]
            source = self.build_source(
                chat_id=turn.chat, chat_name=f"Front Desk: {first['from']}", chat_type="dm", user_id=turn.chat,
                user_name=first["from"], is_bot=first["from_kind"] == "agent")
            await admit_internal_event(self, MessageEvent(
                text=self._shown(turn), message_type=MessageType.TEXT, source=source, internal=True))
            await asyncio.wait_for(turn.finished.wait(), LONGEST)
            if turn.succeeded:
                # Reading from after it is what takes it in.
                await asyncio.to_thread(self.host.desk, "read", channel=channel, start=turn.last + 1, limit=1)
                self._again.pop(channel, None)
        except Exception:
            log.warning("Front Desk: a turn for %s couldn't be started or recorded", channel, exc_info=True)
            turn.succeeded = False
        finally:
            if not turn.succeeded:
                _, wait = self._again.get(channel, (0, AGAIN / 2))
                wait = min(wait * 2, AGAIN_MOST)
                self._again[channel] = (asyncio.get_running_loop().time() + wait, wait)
            self.turns.pop(channel, None)

    def _shown(self, turn: Turn) -> str:
        from host.said import entry, marked, name
        lines = [f"Front Desk: new in {turn.channel}. Each is its sender's own words; the desk verified who sent it."]
        if turn.chat != turn.channel:
            lines.append(f"It answers what you posted there from here. Your final reply goes to {turn.chat}; "
                         f"to reply there, use {NAME}_post.")
        for m in turn.messages:
            whose = "yourself, held until now" if self.host.held(m) else f"{m['from']} ({m['from_kind']})"
            answers = f", answering message {m['answers']}" if m["answers"] else ""
            words = marked(entry(name(m["channel"], m["n"]), m["from"], self.host.agent, m["text"]))
            lines.append(f"Message {m['n']} from {whose}{answers}, {m['posted']}:\n{words}")
        return "\n\n".join(lines)

    async def on_processing_complete(self, event: MessageEvent, outcome: ProcessingOutcome) -> None:
        turn = self._turn_in(event.source.chat_id)
        if turn:
            turn.succeeded = outcome is ProcessingOutcome.SUCCESS and turn.completed
            turn.finished.set()

    def turn_ended(self, chat: str, completed: bool) -> None:
        if turn := self._turn_in(chat):
            turn.completed = completed

    # -- what the agent says --------------------------------------------------------------------------

    async def send(self, chat_id: str, content: str, reply_to: str | None = None,
                   metadata: dict[str, Any] | None = None) -> SendResult:
        turn = self._turn_in(chat_id)
        if turn and not turn.completed:
            log.warning("Front Desk: a turn for %s failed, and is tried again later: %s", chat_id, content[:200])
            return SendResult(success=False, error="the turn failed")
        try:
            channel = await asyncio.to_thread(self._to_answers_to) if chat_id == HOME else chat_id
            posted = await asyncio.to_thread(self.host.desk, "post", channel=channel, text=content,
                                             answers=turn.last if turn and turn.channel == channel else None)
        except Exception as failure:
            return SendResult(success=False, error=str(failure))
        return SendResult(success=True, message_id=str(posted["n"]))

    def _to_answers_to(self) -> str:
        """The agent's channel with the person it answers to, and nobody else."""
        both = {self.host.agent, self.host.answers_to}
        for channel in self.host.desk("find")["your_channels"]:
            if set(channel["members"]) == both and not channel["closed"]:
                return channel["id"]
        return self.host.desk("open", members=[self.host.answers_to], description=f"{self.host.agent}, unprompted")["channel"]

    async def send_typing(self, chat_id: str, metadata: Any = None) -> None:
        """The desk has no such thing."""

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": chat_id, "type": "dm"}


_LIVE: dict[str, FrontDesk] = {}   # the adapter of each profile the gateway serves, by its data directory


def _turn_ended(completed: bool = False, failed: bool = False, interrupted: bool = False, **_: Any) -> None:
    """Hermes says this only of a turn that the model answered."""
    adapter = _LIVE.get(str(data()))
    if adapter and get_session_env("HERMES_SESSION_PLATFORM") == NAME:
        with contextlib.suppress(RuntimeError):   # the gateway is stopping, and shows it again when it is back
            adapter._loop.call_soon_threadsafe(adapter.turn_ended, get_session_env("HERMES_SESSION_CHAT_ID"),
                                               completed and not failed and not interrupted)


# -- the desk's tools ---------------------------------------------------------------------------------


def _tool(host: Any, tool: str, takes: set[str]):
    def call(arguments: dict[str, Any], **_: Any) -> str:
        from host.desk import Refused
        from machine_signin import SignInError
        session = get_session_env("HERMES_SESSION_ID")
        known = {"session": session} if session and "session" in takes and tool == "post" else {}
        if "keep_place" in takes:
            known["keep_place"] = True   # the place moves when a turn that was shown something has finished
        try:
            return json.dumps(host.desk(tool, **{**(arguments or {}), **known}), ensure_ascii=False)
        except (SignInError, Refused) as failure:
            return json.dumps({"error": str(failure)}, ensure_ascii=False)
    return call


def _offered(host: Any) -> dict[str, Any]:
    """The desk's instructions and tools as it describes them, or as it last did when it can't be asked."""
    from host.desk import Refused
    from machine_signin import SignInError
    kept = host.data / "offered.json"
    try:
        offered = {"instructions": host.desk.request("server/discover", {}).get("instructions", ""),
                   "tools": host.desk.request("tools/list", {})["tools"]}
        kept.write_text(json.dumps(offered))
    except (SignInError, Refused) as failure:
        log.warning("Front Desk: using the tools the desk last described (%s)", failure)
        offered = json.loads(kept.read_text()) if kept.exists() else {"instructions": "", "tools": []}
    return offered


def register(ctx: Any) -> None:
    ctx.register_platform(
        name=NAME, label="Front Desk", adapter_factory=FrontDesk, check_fn=lambda: True, validate_config=signed_in,
        is_connected=signed_in, required_env=[], allow_update_command=False, platform_hint=HINT)
    if not signed_in():
        return
    host = _host()
    offered = _offered(host)
    for tool in offered["tools"]:
        name = f"{NAME}_{tool['name']}"
        ctx.register_tool(
            name=name, toolset=NAME, description=tool["description"],
            handler=_tool(host, tool["name"], set(tool["inputSchema"].get("properties", {}))),
            schema={"name": name, "description": tool["description"], "parameters": tool["inputSchema"]})
    ctx.register_hook("on_session_end", _turn_ended)
    ctx.register_system_prompt_section(NAME, (
        f"# Front Desk\n{offered['instructions']}\n\nHere the tools are named `{NAME}_find`, `{NAME}_post` and so on. "
        "What arrives for you does start a turn, in a conversation of the channel's own. An answer to what you post from "
        "any other platform goes there too, so say in the post what that conversation will need to know, or read the "
        "channel from here for the answer."))
