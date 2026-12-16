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
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TextIO

from machine_signin import SignInError

from host import said
from host.desk import Refused
from host.host import Host
from host.journal import name
from host.sessions import Session

RETRY_EVERY = 5   # seconds between tries at a desk that couldn't be reached, or that this agent isn't signed in to
METHOD_NOT_FOUND, INTERNAL_ERROR = -32601, -32603


class Tools:
    def __init__(self, host: Host, process: int, out: TextIO) -> None:
        self.host, self.process, self._out = host, process, out
        self._writing = threading.Lock()
        self._offered: dict[str, dict[str, Any]] = {}    # each tool's arguments, by its name

    def serve(self, requests: TextIO) -> None:
        with ThreadPoolExecutor() as pool:
            for line in requests:
                request = json.loads(line)
                if "id" in request and "method" in request:
                    pool.submit(self._answer, request)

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
            self._returned(session, tool, arguments, result)
        return result

    def _completed(self, session: Session, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """The arguments, with those the desk takes for a session that keeps its own places."""
        taken = self._offered.get(tool, {})
        kept = {"session": session.id, "places": self.host.sessions.places(session.id), "keep_place": True}
        arguments = {**arguments, **{name: value for name, value in kept.items() if name in taken}}
        if "keep_place" in taken and arguments.get("start") is None and arguments.get("since") is None:
            arguments["start"] = self.host.sessions.reached(session.id, arguments.get("channel", ""))
        return arguments

    # -- what a result means for the session ----------------------------------------------------------

    def _returned(self, session: Session, tool: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        """Every result passes here on its way to the model."""
        body = result.get("structuredContent") or json.loads(result["content"][0]["text"])
        match tool:
            case "open":
                self.host.sessions.use(session.id, body["channel"], place=1)
            case "join":
                self.host.sessions.use(session.id, body["joined"])
            case "post":
                self._posted(session, arguments, body)
                said.carry(result, [said.entry(name(body), self.host.agent, self.host.agent, arguments["text"])])
            case "read":
                self._read(session, body)
                said.carry(result, [said.entry(name(m), m["from"], self.host.agent, m["text"]) for m in body["messages"]])

    def _posted(self, session: Session, arguments: dict[str, Any], posted: dict[str, Any]) -> None:
        channel = posted["channel"]
        self.host.sessions.use(session.id, channel)
        if self.host.reached(session, channel) == posted["n"]:
            self.host.sessions.was_shown(session.id, channel, posted["n"] + 1)
        if channel == session.channel and arguments.get("answers") is None:
            self.host.sessions.entered(session.id)

    def _read(self, session: Session, page: dict[str, Any]) -> None:
        """A read that leaves nothing out from where the session had got to has shown it what it returned."""
        channel, messages = page["channel"], page["messages"]
        if messages and self.host.sessions.goes_to(session.id, channel) and (
                messages[0]["n"] <= self.host.reached(session, channel)):
            self.host.sessions.was_shown(session.id, channel, page["next"])


def _failed(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def serve(host: Host, process: int) -> None:
    Tools(host, process, sys.stdout).serve(sys.stdin)
