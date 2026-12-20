"""The desk's tools, for the session that started this: an MCP server on stdin and stdout that offers whatever the desk
offers, under this agent's sign-in.

Claude Code can't give its own sign-in for a remote server to a hook or a monitor, so the plugin keeps one sign-in and
passes the tools through. What it adds to a call is what only the host knows: which session is calling, and how far it
has read.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TextIO

from machine_signin import SignInError

from host.desk import Refused, body
from host.host import Host
from host.running import TOOLS
from host.said import carry, entry, name
from host.sessions import Session

RETRY_EVERY = 5   # seconds between tries at a desk that couldn't be reached, or that this agent isn't signed in to
METHOD_NOT_FOUND, INTERNAL_ERROR = -32601, -32603


class Tools:
    def __init__(self, host: Host, process: int, out: TextIO) -> None:
        self.host, self.process, self._out = host, process, out
        self._writing = threading.Lock()
        self._offered: dict[str, dict[str, Any]] = {}    # each tool's arguments, by its name

    def serve(self, requests: TextIO) -> None:
        threading.Thread(target=self._be_beside, daemon=True).start()
        with ThreadPoolExecutor() as pool:
            for line in requests:
                request = json.loads(line)
                if "id" in request and "method" in request:
                    pool.submit(self._answer, request)

    def _be_beside(self) -> None:
        while (held := self.host.sessions.running.beside(self.process, TOOLS)) is None:
            time.sleep(0.05)
        self._held = held

    def _answer(self, request: dict[str, Any]) -> None:
        handler = {"initialize": self._initialize, "ping": lambda _: {}, "tools/list": self._list,
                   "tools/call": self._call}.get(request["method"])
        try:
            reply = ({"result": handler(request.get("params") or {})} if handler else
                     {"error": {"code": METHOD_NOT_FOUND, "message": f"no method {request['method']}"}})
        except Exception as failure:
            reply = {"error": {"code": INTERNAL_ERROR, "message": f"{type(failure).__name__}: {failure}"}}
        self._write({"id": request["id"], **reply})

    def _write(self, message: dict[str, Any]) -> None:
        with self._writing:
            print(json.dumps({"jsonrpc": "2.0", **message}), file=self._out, flush=True)

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            instructions = self.host.desk.request("server/discover", {}).get("instructions", "")
        except (SignInError, Refused) as failure:
            instructions = f"Front Desk: {failure}."
        return {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "frontdesk", "version": "1"}, "instructions": instructions}

    def _list(self, _params: dict[str, Any]) -> dict[str, Any]:
        """The desk's tools as it describes them. While it can't be asked there are none, and Claude Code is told once
        it can."""
        try:
            return {"tools": self._ask_for_tools()}
        except (SignInError, Refused):
            threading.Thread(target=self._announce_tools, daemon=True).start()
            return {"tools": []}

    def _ask_for_tools(self) -> list[dict[str, Any]]:
        tools = self.host.desk.request("tools/list", {})["tools"]
        self._offered = {tool["name"]: tool["inputSchema"].get("properties", {}) for tool in tools}
        return tools

    def _announce_tools(self) -> None:
        while not self._offered:
            time.sleep(RETRY_EVERY)
            try:
                self._ask_for_tools()
            except (SignInError, Refused):
                continue
            self._write({"method": "notifications/tools/list_changed"})

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        tool, session = params["name"], self.host.sessions.running_in(self.process)
        if session is None:
            return _failed("Front Desk: this session hasn't started at the desk: the plugin's hooks didn't run")
        arguments = self._completed(session, tool, params.get("arguments") or {})
        try:
            result = self.host.desk.request("tools/call", {"name": tool, "arguments": arguments})
        except (SignInError, Refused) as failure:
            return _failed(f"Front Desk: {failure}")
        if not result.get("isError"):
            try:
                self._returned(session, tool, arguments, result)
            except Exception:
                traceback.print_exc()   # the desk has done what was asked, whatever goes wrong here afterwards
        return result

    def _completed(self, session: Session, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """The arguments, with those the desk takes for a session that keeps its own places."""
        taken, given = self._offered.get(tool, {}), self.host.sessions.given_to(session.id)
        kept = {"session": session.id, "places": given, "keep_place": True}
        arguments = {**arguments, **{name: value for name, value in kept.items() if name in taken}}
        if "keep_place" in taken and arguments.get("start") is None and arguments.get("since") is None:
            arguments["start"] = given.get(arguments.get("channel"))
        return arguments

    # -- what a result means for the session ----------------------------------------------------------

    def _returned(self, session: Session, tool: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        """Every result passes here on its way to the model."""
        sessions, agent, said = self.host.sessions, self.host.agent, body(result)
        match tool:
            case "open":
                sessions.use(session.id, said["channel"])
            case "join":
                sessions.use(session.id, said["joined"])
            case "leave":
                sessions.drop(said["left"])
            case "post" if said["state"] == "held":
                sessions.use(session.id, said["channel"])    # nothing is in the channel yet
            case "post":
                carry(result, [entry(name(said["channel"], said["n"]), agent, agent, arguments["text"])])
                self._posted(session, arguments, said, result)
            case "read":
                carry(result, [entry(name(said["channel"], m["n"]), m["from"], agent, m["text"]) for m in said["messages"]])
                sessions.was_shown(session.id, sessions.is_for(session.id, said["messages"]))

    def _posted(self, session: Session, arguments: dict[str, Any], posted: dict[str, Any], result: dict[str, Any]) -> None:
        sessions, channel, answers = self.host.sessions, posted["channel"], arguments.get("answers")
        message = {"channel": channel, "n": posted["n"], "answers": answers,
                   "arrive": arguments.get("arrive") or "wake", "for": arguments.get("for_members") or []}
        is_entry = channel == session.channel and answers is None and message["arrive"] == "wait"
        given = sessions.posted(session.id, message, arguments["text"] if is_entry else None)
        if answers is None and sessions.is_own(channel) and arguments.get("arrive") != "wait":
            if not given or channel == session.channel:
                result["content"].append({"type": "text", "text": "No other session of this agent is given that message. "
                                                                  + self.host.reaching_others()})
            elif sessions.is_waiting(session.id, message):
                result["content"].append({"type": "text", "text": "The session that message is for isn't open. The "
                                                                  "message waits for it there, and may never be read."})


def _failed(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def serve(host: Host, process: int) -> None:
    Tools(host, process, sys.stdout).serve(sys.stdin)
