"""The desk, as this agent: one tool call at a time, and the stream of a channel's messages.

Every request stands alone, as MCP's 2026-07-28 protocol has it, so a desk that restarts loses nothing here.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.client import HTTPException, HTTPResponse
from typing import IO, Any

from machine_signin import NotSignedIn, SignIn, Unreachable

PROTOCOL = "2026-07-28"
EVENTS = "io.modelcontextprotocol/events"
TIMEOUT = 15
QUIET = 75   # seconds a stream may say nothing: the desk sends a heartbeat at least every 60


class Refused(Exception):
    """The desk answered, and said no."""


class Desk:
    def __init__(self, signin: SignIn) -> None:
        self.signin = signin

    def __call__(self, tool: str, **arguments: Any) -> dict[str, Any]:
        """What a tool returned. Raises Refused when it failed."""
        result = self.request("tools/call", {"name": tool, "arguments": arguments})
        if result.get("isError"):
            raise Refused(result["content"][0]["text"])
        return body(result)

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._open(method, params, TIMEOUT) as response:
            return self._result(_read(response))

    def arrivals(self, channel: str) -> Iterator[bool]:
        """Yields each time the desk says anything about a channel, at least every QUIET seconds: whether a message may have
        arrived there. One may have once the desk begins to listen, and has with each message. Raises Refused when the
        desk won't say more."""
        with self._open("events/stream", {"name": "channel.message", "arguments": {"channel": channel}},
                        QUIET) as response:
            if response.headers.get_content_type() == "application/json":
                self._result(_read(response))   # no stream was opened, and this says why
                return
            try:
                for line in response:
                    if not line.startswith(b"data:"):
                        continue
                    frame = json.loads(line[5:])
                    if frame.get("method") == "notifications/events/terminated":
                        raise Refused(frame["params"]["error"]["message"])
                    yield frame.get("method") in ("notifications/events/active", "notifications/events/event")
            except (OSError, HTTPException, ValueError) as lost:
                raise Unreachable(f"the stream of {channel} was lost ({lost})") from lost

    def _open(self, method: str, params: dict[str, Any], timeout: float) -> HTTPResponse:
        token = self.signin.token()
        try:
            return self._send(method, params, token, timeout)
        except urllib.error.HTTPError as refusal:
            if refusal.code != 401:
                raise self._failed(refusal) from refusal
        try:
            return self._send(method, params, self.signin.token(refused=token), timeout)
        except urllib.error.HTTPError as refusal:
            raise self._failed(refusal) from refusal

    def _send(self, method: str, params: dict[str, Any], token: str, timeout: float) -> HTTPResponse:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": PROTOCOL,
                   "Mcp-Method": method, **({"Mcp-Name": params["name"]} if "name" in params else {})}
        meta = {"io.modelcontextprotocol/protocolVersion": PROTOCOL,
                "io.modelcontextprotocol/clientCapabilities": {"extensions": {EVENTS: {}}}}
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": meta}}
        known = self.signin.known
        if known is None:
            raise NotSignedIn("this agent isn't signed in to a desk")
        request = urllib.request.Request(known["url"] + "/mcp", json.dumps(body).encode(), headers)
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except (OSError, HTTPException) as lost:
            raise Unreachable(f"the desk at {known['url']} couldn't be reached "
                              f"({getattr(lost, 'reason', lost)})") from lost

    def _failed(self, refusal: urllib.error.HTTPError) -> Exception:
        if refusal.code == 401:
            return NotSignedIn("the desk no longer accepts this agent's sign-in")
        try:
            return Refused(_read(refusal)["error"]["message"])
        except (Unreachable, KeyError, TypeError):
            return Unreachable(f"the desk couldn't answer ({refusal.code} {refusal.reason})")

    def _result(self, reply: Any) -> dict[str, Any]:
        match reply:
            case {"error": {"message": why}}:
                raise Refused(why)
            case {"result": {**result}}:
                return result
        raise Unreachable("the desk's answer made no sense")


def body(result: dict[str, Any]) -> dict[str, Any]:
    """What a tool's result says."""
    return result.get("structuredContent") or json.loads(result["content"][0]["text"])


def _read(response: IO[bytes]) -> Any:
    try:
        return json.load(response)
    except (OSError, HTTPException, ValueError) as lost:
        raise Unreachable(f"the desk's answer was cut off ({lost})") from lost
