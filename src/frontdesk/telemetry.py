"""What the server says about itself: JSON log lines on stdout, and traces over OTLP."""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

from mcp.server.context import (
    CallNext,
    HandlerResult,
    ServerMiddleware,
    ServerRequestContext,
)
from mcp.shared.exceptions import MCPError
from mcp_types.jsonrpc import INTERNAL_ERROR
from opentelemetry import trace
from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor
from opentelemetry.instrumentation.starlette import StarletteInstrumentor
from opentelemetry.sdk.resources import SERVICE_VERSION, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.trace import Span, StatusCode
from pydantic import ValidationError
from starlette.applications import Starlette

tracer = trace.get_tracer("frontdesk")


class JsonLines(logging.Formatter):
    """One JSON object per line, in the fields Railway reads: ``level`` and ``message``, plus the active trace."""

    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, Any] = {"level": record.levelname.lower(), "logger": record.name,
                                "message": record.getMessage()}
        context = trace.get_current_span().get_span_context()
        if context.is_valid:
            line["trace_id"], line["span_id"] = format(context.trace_id, "032x"), format(context.span_id, "016x")
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        return json.dumps(line)


def log_as_json_lines() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLines())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def start_tracing(exporter: SpanExporter, version: str | None) -> None:
    """Send this process's spans to ``exporter``. Once per process: the tracer provider is global."""
    provider = TracerProvider(resource=Resource.create({SERVICE_VERSION: version} if version else {}))
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    AsyncPGInstrumentor().instrument()


def trace_requests(app: Starlette) -> None:
    StarletteInstrumentor.instrument_app(app, server_request_hook=_hide_query_values)


def _hide_query_values(span: Span, scope: dict[str, Any]) -> None:
    """Sign-in carries one-time codes and state in its query strings, so spans keep only the parameter names."""
    query = scope.get("query_string", b"").decode("latin-1")
    if not query or not span.is_recording():
        return
    hidden = "&".join(f"{part.partition('=')[0]}=REDACTED" for part in query.split("&"))
    span.set_attribute("url.query", hidden)
    url = span.attributes.get("http.url")
    if isinstance(url, str):
        span.set_attribute("http.url", f"{url.partition('?')[0]}?{hidden}")


def refused() -> None:
    """Marks the message being handled as refused: the desk worked, and the caller asked for what it may not have.

    The status is set to OK because the SDK's OpenTelemetry middleware marks every error reply failed after the
    handler returns, and an OK status is final."""
    span = trace.get_current_span()
    span.set_attribute("frontdesk.refused", True)
    span.set_status(StatusCode.OK)


class Refusals(ServerMiddleware[Any]):
    """An error reply other than an internal error is the caller's: it marks the message refused, not failed."""

    async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        try:
            return await call_next(ctx)
        except MCPError as error:
            if error.error.code != INTERNAL_ERROR:
                refused()
            raise
        except ValidationError:
            refused()
            raise
