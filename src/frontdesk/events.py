"""Events (docs/interfaces/EVENTS.md): MCP's events extension, io.modelcontextprotocol/events.

A client subscribes to a channel's messages by polling (`events/poll`) or by holding a stream open
(`events/stream`). An event's cursor is the pointer Read uses, written as a string. Webhook delivery
(`events/subscribe`) isn't offered.
"""

from __future__ import annotations

import logging
from contextlib import aclosing
from datetime import timedelta
from typing import Any

import asyncpg
from mcp.server.extension import Extension, MethodBinding
from mcp.server.mcpserver import require_client_extension
from mcp.shared.exceptions import MCPError
from mcp.shared.inbound import decode_header_value
from mcp_types import RequestParams
from mcp_types.jsonrpc import HEADER_MISMATCH, INVALID_PARAMS
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, Field

from frontdesk.deliver import Arrivals, arrived, follow
from frontdesk.message import Message
from frontdesk.read import MOST
from frontdesk.signin import Approvals
from frontdesk.store import Closed, NoChannel, Refused
from frontdesk.tools import Shown, view

log = logging.getLogger(__name__)

IDENTIFIER = "io.modelcontextprotocol/events"
MESSAGE = "channel.message"
SUBSCRIPTION_ID = "io.modelcontextprotocol/subscriptionId"
NOT_FOUND, FORBIDDEN, UNSUPPORTED = -32023, -32024, -32026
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
    "payloadSchema": Shown.model_json_schema(mode="serialization"),
}


class ListParams(RequestParams):
    cursor: str | None = None


class SubscriptionParams(RequestParams):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    cursor: str | None = Field(default=None, pattern=r"^[0-9]{1,18}$")   # a number a read or an event returned
    max_age_ms: int | None = Field(default=None, ge=0, le=10**12)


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

    @staticmethod
    def _asked(ctx, params: SubscriptionParams) -> tuple[str, int | None, timedelta | None]:
        """The channel a subscription is for, the pointer it starts from, and how old its messages may be."""
        require_client_extension(ctx, IDENTIFIER)
        if ctx.request is not None and decode_header_value(ctx.request.headers.get("mcp-name")) != params.name:
            raise MCPError(HEADER_MISMATCH, "the Mcp-Name header doesn't match the event name")
        if params.name != MESSAGE:
            raise MCPError(NOT_FOUND, f"no event {params.name!r}", {"kind": "event"})
        channel = params.arguments.get("channel")
        if not isinstance(channel, str) or set(params.arguments) != {"channel"}:
            raise MCPError(INVALID_PARAMS, "arguments are {\"channel\": \"<channel id>\"}")
        return (channel, None if params.cursor is None else int(params.cursor),
                None if params.max_age_ms is None else timedelta(milliseconds=params.max_age_ms))

    async def poll(self, ctx, params: PollParams) -> dict[str, Any]:
        channel, pointer, max_age = self._asked(ctx, params)
        try:
            async with self.pool.acquire() as db:
                page = await arrived(db, await self.approvals.acting(db), channel, pointer, max_age,
                                     params.max_events or MOST)
        except Refused as refusal:
            raise _ended(refusal) from refusal
        return {"resultType": "complete", "events": [_occurrence(m) for m in page.messages], "cursor": str(page.next),
                "truncated": page.skipped, "hasMore": page.more, "nextPollMs": NEXT_POLL_MS}

    async def stream(self, ctx, params: StreamParams) -> dict[str, Any]:
        channel, pointer, max_age = self._asked(ctx, params)
        meta = {SUBSCRIPTION_ID: ctx.request_id}
        heartbeat_ms = max(FASTEST_HEARTBEAT_MS, min(params.heartbeat_ms or HEARTBEAT_MS, SLOWEST_HEARTBEAT_MS))

        async def notify(method: str, body: dict[str, Any]) -> None:
            await ctx.session.send_notification(_Notification(method=method, params={**body, "_meta": meta}),
                                                related_request_id=ctx.request_id)

        async with aclosing(follow(self.pool, self.arrivals, self.approvals.acting, channel, pointer, max_age,
                                   heartbeat_ms / 1000)) as pages:
            try:
                page = await anext(pages)
            except Refused as refusal:
                raise _ended(refusal) from refusal
            await notify("notifications/events/active",
                         {"cursor": str(page.start), "truncated": page.skipped, "heartbeatMs": heartbeat_ms})
            try:
                while True:
                    for message in page.messages:
                        await notify("notifications/events/event",
                                     {**_occurrence(message), "cursor": str(message.seq + 1)})
                    page = await anext(pages)
                    if not page.messages:
                        await notify("notifications/events/heartbeat", {"cursor": str(page.next)})
            except Refused as refusal:
                log.info("event stream for %s ended: %s", channel, refusal)
                await notify("notifications/events/terminated", {"error": _ended(refusal).error.model_dump()})
        return {"resultType": "complete", "_meta": meta}


def _ended(refusal: Refused) -> MCPError:
    """Why a subscription can't start, or has ended. A channel the subscriber may not know of is not found. One that
    is closed has nothing more to offer, though they can still read it. Anything else they may not have is forbidden."""
    if isinstance(refusal, NoChannel):
        return MCPError(NOT_FOUND, str(refusal), {"kind": "channel"})
    if isinstance(refusal, Closed):
        return MCPError(UNSUPPORTED, str(refusal), {"feature": MESSAGE, "reason": "channel_closed"})
    return MCPError(FORBIDDEN, str(refusal))
