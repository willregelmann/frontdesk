"""What the server says about itself, as Railway reads it: JSON log lines and traces."""

import io
import json
import logging
from contextlib import contextmanager
from urllib.parse import quote

from opentelemetry.trace import StatusCode
from test_events import call

from frontdesk.telemetry import JsonLines, tracer


@contextmanager
def server_log():
    """What the server writes to stdout, as a list of lines: the root handler the server installs at start.
    pytest's own log capture attaches to loggers that don't propagate, so it sees lines the server never writes."""
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.setFormatter(JsonLines())
    root = logging.getLogger()
    level = root.level
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    lines: list[dict] = []
    try:
        yield lines
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
        lines += [json.loads(line) for line in out.getvalue().splitlines()]


async def test_sign_in_codes_reach_neither_logs_nor_traces(desk, spans):
    with server_log() as lines:
        await desk.token(await desk.sign_in("quill", 4401))
        await desk.http.get("/signin/github", params={"state": "expired", "code": "quill:4401"})
    written = [line["message"] for line in lines if line["logger"] != "httpx2"]  # httpx2 here is the test's client
    recorded = [str(value) for span in spans() for value in span.attributes.values()]
    assert written, "the server wrote nothing, so this test saw nothing"
    for secret in ("quill:4401", quote("quill:4401")):
        assert not [line for line in written if secret in line]
        assert not [value for value in recorded if secret in value]


async def test_a_refused_tool_call_is_not_a_failed_span(desk, spans):
    token = await desk.access("wick", 4402)
    async with desk.mcp(token) as client:
        refused = await client.call_tool("post", {"channel": "ch_000000000000", "text": "anyone?"})
    assert refused.is_error
    [span] = [s for s in spans() if s.name == "tools/call post"]
    assert span.status.status_code is not StatusCode.ERROR
    assert span.attributes["frontdesk.refused"]


async def test_a_refused_protocol_request_is_not_a_failed_span(desk, spans):
    token = await desk.access("tally", 4403)
    reply = await call(desk, token, "events/poll", {"name": "channel.message",
                                                     "arguments": {"channel": "ch_000000000000"}})
    assert "error" in reply
    [span] = [s for s in spans() if s.name == "events/poll channel.message"]
    assert span.status.status_code is not StatusCode.ERROR
    assert span.attributes["frontdesk.refused"]


def test_a_log_line_is_one_json_object_with_its_level_and_trace():
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.setFormatter(JsonLines())
    logger = logging.getLogger("frontdesk.test_telemetry")
    logger.addHandler(handler)
    try:
        with tracer.start_as_current_span("work") as span:
            logger.warning("refused, as it should be")
            try:
                raise ConnectionResetError("the database went away")
            except ConnectionResetError:
                logger.exception("the desk failed")
    finally:
        logger.removeHandler(handler)
    warning, failure = (json.loads(line) for line in out.getvalue().splitlines())
    assert (warning["level"], failure["level"]) == ("warning", "error")
    assert warning["trace_id"] == format(span.get_span_context().trace_id, "032x")
    assert "ConnectionResetError" in failure["exception"]
