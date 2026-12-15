"""Events (docs/interfaces/EVENTS.md): MCP's events extension, io.modelcontextprotocol/events.

A client subscribes to a channel's messages by polling (`events/poll`) or by holding a stream open
(`events/stream`). An event's cursor is the pointer Read uses, written as a string. Webhook delivery
(`events/subscribe`) isn't offered.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import asyncpg
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.extension import Extension, MethodBinding
from mcp.server.mcpserver import require_client_extension
from mcp.shared.exceptions import MCPError
from mcp.shared.inbound import decode_header_value
from mcp_types import RequestParams
from mcp_types.jsonrpc import HEADER_MISMATCH, INVALID_PARAMS
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, Field

from frontdesk.deliver import Arrivals, follow, pending, start
from frontdesk.identity import Identity
from frontdesk.message import Message
from frontdesk.read import MOST
from frontdesk.signin import Approvals, approved
from frontdesk.store import NoChannel, Refused
from frontdesk.tools import view

log = logging.getLogger(__name__)

IDENTIFIER = "io.modelcontextprotocol/events"
MESSAGE = "channel.message"
SUBSCRIPTION_ID = "io.modelcontextprotocol/subscriptionId"
NOT_FOUND, FORBIDDEN = -32023, -32024
NEXT_POLL_MS = 2000
HEARTBEAT_MS, FASTEST_HEARTBEAT_MS, SLOWEST_HEARTBEAT_MS = 30_000, 5_000, 60_000

MESSAGE_EVENT = {
    "name": MESSAGE,
    "title": "Message in a channel",
    "description": "A message added to a channel you can read, as `read` returns it. The cursor is the number "
                   "to `read` from next. Receiving it never counts as having read it.",
    "delivery": ["poll", "push"],
    "inputSchema": {
        "type": "object",
        "properties": {"channel": {"type": "string", "description": "The channel to follow, e.g. ch_19a2692b71c6"}},
        "required": ["channel"],
        "additionalProperties": False,
    },
    "payloadSchema": {
        "type": "object",
        "properties": {
            "n": {"type": "integer", "description": "Its number in the channel"},
            "id": {"type": "string"},
            "from": {"type": "string"},
            "from_kind": {"type": "string", "enum": ["agent", "person"]},
            "text": {"type": "string"},
            "answers": {"type": ["integer", "null"]},
            "arrive": {"type": "string", "enum": ["wake", "wait"]},
            "for": {"type": "array", "items": {"type": "string"}},
            "posted": {"type": "string", "format": "date-time"},
            "sender_had_read_to": {"type": "integer"},
        },
        "required": ["n", "id", "from", "text", "posted"],
    },
}


class ListParams(RequestParams):
    cursor: str | None = None


class SubscriptionParams(RequestParams):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    cursor: str | None = None
    max_age_ms: int | None = None


class PollParams(SubscriptionParams):
    max_events: int | None = None


class StreamParams(SubscriptionParams):
    heartbeat_ms: int | None = None


class _Notification(BaseModel):
    method: str
    params: dict[str, Any]


def _occurrence(message: Message) -> dict[str, Any]:
    return {"eventId": str(message.id), "name": MESSAGE, "timestamp": message.posted_at.isoformat(),
            "data": view(message)}


class Events(Extension):
    identifier = IDENTIFIER

    def __init__(self, pool: asyncpg.Pool, arrivals: Arrivals, approvals: Approvals):
        self.pool, self.arrivals, self.approvals = pool, arrivals, approvals

    def methods(self) -> list[MethodBinding]:
        modern = frozenset(MODERN_PROTOCOL_VERSIONS)
        return [MethodBinding("events/list", ListParams, self.list, modern),
                MethodBinding("events/poll", PollParams, self.poll, modern),
                MethodBinding("events/stream", StreamParams, self.stream, modern)]

    async def list(self, ctx, params: ListParams) -> dict[str, Any]:
        require_client_extension(ctx, IDENTIFIER)
        return {"resultType": "complete", "events": [MESSAGE_EVENT]}

    async def _subscriber(self, ctx, db: asyncpg.Connection, params: SubscriptionParams) -> tuple[Identity, str]:
        require_client_extension(ctx, IDENTIFIER)
        if ctx.request is not None and decode_header_value(ctx.request.headers.get("mcp-name")) != params.name:
            raise MCPError(HEADER_MISMATCH, "the Mcp-Name header doesn't match the event name")
        if params.name != MESSAGE:
            raise MCPError(NOT_FOUND, f"no event {params.name!r}", {"kind": "event"})
        channel = params.arguments.get("channel")
        if not isinstance(channel, str) or set(params.arguments) != {"channel"}:
            raise MCPError(INVALID_PARAMS, "arguments are {\"channel\": \"<channel id>\"}")
        me = await approved(db)
        if me is None:
            raise MCPError(FORBIDDEN, "this connection doesn't act as anyone listed: sign in again")
        return me, channel

    async def _start(self, db: asyncpg.Connection, me: Identity, channel: str, params: SubscriptionParams):
        if params.cursor is not None and not params.cursor.isdigit():
            raise MCPError(INVALID_PARAMS, "a cursor is the number a read or an event returned")
        max_age = timedelta(milliseconds=params.max_age_ms) if params.max_age_ms is not None else None
        try:
            return await start(db, me, channel, int(params.cursor) if params.cursor else None, max_age)
        except Refused as refusal:
            raise _unreadable(refusal) from refusal

    async def poll(self, ctx, params: PollParams) -> dict[str, Any]:
        async with self.pool.acquire() as db:
            me, channel = await self._subscriber(ctx, db, params)
            begin = await self._start(db, me, channel, params)
            try:
                page = await pending(db, me, channel, begin.at, params.max_events or MOST)
            except Refused as refusal:
                raise _unreadable(refusal) from refusal
        return {"resultType": "complete", "events": [_occurrence(m) for m in page.messages], "cursor": str(page.next),
                "truncated": begin.gap, "hasMore": page.more, "nextPollMs": NEXT_POLL_MS}

    async def stream(self, ctx, params: StreamParams) -> dict[str, Any]:
        meta = {SUBSCRIPTION_ID: ctx.request_id}
        heartbeat_ms = max(FASTEST_HEARTBEAT_MS, min(params.heartbeat_ms or HEARTBEAT_MS, SLOWEST_HEARTBEAT_MS))
        async with self.pool.acquire() as db:
            me, channel = await self._subscriber(ctx, db, params)
            begin = await self._start(db, me, channel, params)
        token = get_access_token()

        async def notify(method: str, body: dict[str, Any]) -> None:
            await ctx.session.send_notification(_Notification(method=method, params={**body, "_meta": meta}),
                                                related_request_id=ctx.request_id)

        await notify("notifications/events/active",
                     {"cursor": str(begin.at), "truncated": begin.gap, "heartbeatMs": heartbeat_ms})
        try:
            async for page in follow(self.pool, self.arrivals, me, channel, begin.at, heartbeat_ms / 1000):
                if await self.approvals.load_access_token(token.token) is None:
                    log.info("event stream for %s ended: its approval was withdrawn or ran out", channel)
                    await notify("notifications/events/terminated", {"error": {
                        "code": FORBIDDEN, "message": "this connection's approval was withdrawn or ran out"}})
                    break
                for message in page.messages:
                    await notify("notifications/events/event", {**_occurrence(message), "cursor": str(message.seq + 1)})
                if not page.messages:
                    await notify("notifications/events/heartbeat", {"cursor": str(page.next)})
        except Refused as refusal:
            log.info("event stream for %s ended: its subscriber can no longer read the channel", channel)
            await notify("notifications/events/terminated", {"error": _unreadable(refusal).error.model_dump()})
        return {"resultType": "complete", "_meta": meta}


def _unreadable(refusal: Refused) -> MCPError:
    """A channel the subscriber may not know of is not found. One they know of but can't read is forbidden."""
    if isinstance(refusal, NoChannel):
        return MCPError(NOT_FOUND, str(refusal), {"kind": "channel"})
    return MCPError(FORBIDDEN, str(refusal))
