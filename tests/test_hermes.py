"""docs/interfaces/HOOKS.md, for the Hermes plugin in plugin/: a real `hermes gateway run` against the real desk, signed in
as a person approves it, with only the model stood in for.

Needs a Hermes checkout with its virtual environment in `venv`: FRONTDESK_TEST_HERMES=~/.hermes/hermes-agent
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_claude_code import PLUGIN, acting, in_a_browser

HERMES = os.environ.get("FRONTDESK_TEST_HERMES")
pytestmark = pytest.mark.skipif(not HERMES, reason="set FRONTDESK_TEST_HERMES to a Hermes checkout")
SOON = 60


class Model:
    """Answers each turn with what ``says`` returns for the last thing it was shown: words, or a tool and its arguments."""

    def __init__(self) -> None:
        self.shown: list[str] = []
        self.says = lambda shown: "heard"
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self._send(json.dumps({"data": [{"id": "fake"}]}).encode(), "application/json")

            def do_POST(self):
                asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if "messages" not in asked:   # Hermes asks other kinds of server what they can do
                    self.send_error(404)
                    return
                last = asked["messages"][-1]
                shown = last["content"] if isinstance(last["content"], str) else json.dumps(last["content"])
                if not asked.get("tools") or (last["role"] == "user" and "Front Desk: new in" not in shown):
                    said = "a title"   # or anything else Hermes asks for itself, such as a review of what to remember
                elif last["role"] == "tool":
                    said = "done"
                else:
                    model.shown.append(shown)
                    said = model.says(shown)
                if said is None:
                    self.send_error(400, "the model is down")
                    return
                message = {"role": "assistant", "content": said}
                if isinstance(said, tuple):
                    call = {"index": 0, "id": "c1", "type": "function",
                            "function": {"name": "tool_call", "arguments": json.dumps(   # how Hermes offers a plugin's tools
                                {"calls": [{"name": said[0], "arguments": said[1]}]})}}
                    message = {"role": "assistant", "content": None, "tool_calls": [call]}
                why = "tool_calls" if isinstance(said, tuple) else "stop"
                usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
                about = {"id": "x", "created": 0, "model": "fake", "usage": usage}
                if not asked.get("stream"):
                    self._send(json.dumps({**about, "object": "chat.completion", "choices": [
                        {"index": 0, "message": message, "finish_reason": why}]}).encode(), "application/json")
                    return
                parts = [{"delta": message, "finish_reason": None}, {"delta": {}, "finish_reason": why}]
                self._send(b"".join(b"data: " + json.dumps({**about, "object": "chat.completion.chunk", "choices": [
                    {"index": 0, **part}]}).encode() + b"\n\n" for part in parts) + b"data: [DONE]\n\n", "text/event-stream")

            def _send(self, body: bytes, kind: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class Gateway:
    def __init__(self, root: Path, model: Model, home: Path | None = None) -> None:
        self.root, self.home, self.model = root, home or root / ".hermes", model
        (self.home / "plugins").mkdir(parents=True)
        (self.home / "plugins" / "frontdesk").symlink_to(PLUGIN)
        quiet = "{tool_progress: false, interim_assistant_messages: false, long_running_notifications: false}"
        (self.home / "config.yaml").write_text(
            f"model: {{provider: custom, default: fake, base_url: '{model.url}', api_key: none}}\n"
            "plugins: {enabled: [frontdesk]}\nplatforms: {frontdesk: {enabled: true}}\nmemory: {memory_enabled: false}\n"
            f"agent: {{api_max_retries: 1}}\ndisplay: {{platforms: {{frontdesk: {quiet}}}}}\n")

    @property
    def environment(self) -> dict[str, str]:
        kept = {name: os.environ[name] for name in ("PATH", "LANG") if name in os.environ}
        return {**kept, "HOME": str(self.root), "HERMES_HOME": str(self.home), "HERMES_STATE_DB_GUARD_BYPASS": "1"}

    async def signs_in(self, desk, name: str) -> None:
        connecting = await asyncio.create_subprocess_exec(
            sys.executable, PLUGIN / "main.py", self.home / "frontdesk", "connect", desk.base, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env={**self.environment, "BROWSER": "true", "PYTHONUNBUFFERED": "1"})
        said = ""
        while not (link := re.search(r"http\S+/authorize\S+", said)):
            line = await asyncio.wait_for(connecting.stdout.readline(), SOON)
            assert line, said
            said += line.decode()
        out, _ = await connecting.communicate((await in_a_browser(desk, name, link[0])).encode() + b"\n")
        assert connecting.returncode == 0, said + out.decode()

    def run(self) -> None:
        self._said = (self.root / "said").open("w")
        self.process = subprocess.Popen([f"{HERMES}/venv/bin/hermes", "gateway", "run"], env=self.environment,
                                        cwd=self.root, stdout=self._said, stderr=subprocess.STDOUT)

    async def starts(self) -> None:
        before = self.log().count("Front Desk: here as")
        self.run()
        await until(lambda: self.log().count("Front Desk: here as") > before or self.process.poll() is not None, self)
        assert self.process.poll() is None, self.log()[-3000:]

    def stops(self) -> None:
        self.process.kill()
        self.process.wait()
        self._said.close()

    def log(self) -> str:
        logs = [self.root / "said", self.home / "logs" / "agent.log", self.home / "logs" / "gateway.log"]
        return "\n".join(log.read_text(errors="replace") for log in logs if log.exists())


async def until(found, gateway: Gateway, within: float = SOON):
    for _ in range(int(within * 5)):
        result = found()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return result
        await asyncio.sleep(0.2)
    raise AssertionError(f"it never happened:\nshown: {gateway.model.shown}\n{gateway.log()[-6000:]}")


@pytest.fixture
async def wren(desk, tmp_path):
    gateway = Gateway(tmp_path / "wren", Model())
    await gateway.signs_in(desk, "wren")
    await gateway.starts()
    yield gateway
    gateway.stops()
    gateway.model.server.shutdown()


def saying(call, channel: str, words: str):
    async def said():
        return next((m for m in (await call("read", channel=channel, keep_place=True))["messages"] if m["text"] == words), None)
    return said


async def test_a_waking_message_starts_a_turn_and_its_answer_is_posted_back(desk, wren):
    async with acting(desk, "will", 7) as will:
        channel = (await will("open", members=["will/wren"]))["channel"]
        asked = await will("post", channel=channel, text="is the <porch> light on?")

        answer = await until(saying(will, channel, "heard"), wren)

        assert (answer["from"], answer["answers"]) == ("will/wren", asked["n"])
        assert len(wren.model.shown) == 1
        assert "is the &lt;porch&gt; light on?" in wren.model.shown[0] and 'by="will"' in wren.model.shown[0]

        async def taken_in():
            return "will/wren" in (await will("what_became", attempt=asked["attempt"]))["taken_in_by"]
        await until(taken_in, wren)


async def test_an_agent_that_has_nothing_to_say_posts_nothing_and_has_still_taken_it_in(desk, wren):
    wren.model.says = lambda shown: "[SILENT]"
    async with acting(desk, "will", 7) as will:
        channel = (await will("open", members=["will/wren"]))["channel"]
        asked = await will("post", channel=channel, text="thanks, that's all")

        async def taken_in():
            return "will/wren" in (await will("what_became", attempt=asked["attempt"]))["taken_in_by"]
        await until(taken_in, wren)

        assert len((await will("read", channel=channel))["messages"]) == 1


async def test_a_message_that_comes_while_the_gateway_is_down_starts_a_turn_when_it_is_back(desk, wren):
    async with acting(desk, "will", 7) as will:
        channel = (await will("open", members=["will/wren"]))["channel"]
        wren.stops()
        await will("post", channel=channel, text="while you were out")
        await wren.starts()

        await until(saying(will, channel, "heard"), wren)


async def test_a_waiting_message_starts_no_turn_and_is_shown_with_the_next_that_does(desk, wren):
    async with acting(desk, "will", 7) as will:
        channel = (await will("open", members=["will/wren"]))["channel"]
        await will("post", channel=channel, text="no hurry", arrive="wait")
        await asyncio.sleep(8)
        assert wren.model.shown == []

        await will("post", channel=channel, text="now")
        await until(saying(will, channel, "heard"), wren)

        assert len(wren.model.shown) == 1 and "no hurry" in wren.model.shown[0] and "now" in wren.model.shown[0]


async def test_an_answer_reaches_the_conversation_that_posted_what_it_answers(desk, wren):
    async with acting(desk, "will", 7) as will, acting(desk, "foil", 8) as foil:
        mine = (await will("open", members=["will/wren"]))["channel"]
        theirs = (await foil("open", members=["will/wren"]))["channel"]
        wren.model.says = lambda shown: (
            ("frontdesk_post", {"channel": theirs, "text": "Will asks: ready?"}) if "ask foil" in shown else "Foil is ready")
        await will("post", channel=mine, text="ask foil")
        question = await until(saying(foil, theirs, "Will asks: ready?"), wren)

        await foil("post", channel=theirs, text="yes", answers=question["n"])

        await until(saying(will, mine, "Foil is ready"), wren)   # in the conversation with will, not the one with foil
        assert not await saying(foil, theirs, "Foil is ready")()


async def test_an_agent_starts_turns_however_many_it_already_has(desk, wren):
    async with acting(desk, "will", 7) as will:
        channel = (await will("open", members=["will/wren"]))["channel"]
        async with desk.mcp(await desk.access("will", 7, "new", "ash")) as client:
            await will("invite", channel=channel, name="will/ash")
            for n in range(12):
                await client.call_tool("post", {"channel": channel, "text": f"question {n}"})
                await until(lambda n=n: len(wren.model.shown) > n, wren)


async def test_a_turn_that_failed_takes_nothing_in_and_what_it_was_shown_starts_another(desk, wren):
    wren.model.says = lambda shown: None
    async with acting(desk, "will", 7) as will:
        channel = (await will("open", members=["will/wren"]))["channel"]
        asked = await will("post", channel=channel, text="are you there?")
        await until(lambda: wren.model.shown, wren)
        await asyncio.sleep(10)
        assert "will/wren" not in (await will("what_became", attempt=asked["attempt"]))["taken_in_by"]
        assert len((await will("read", channel=channel, keep_place=True))["messages"]) == 1   # nor is the fault an answer

        wren.model.says = lambda shown: "heard"
        await until(saying(will, channel, "heard"), wren, within=120)


async def test_a_gateway_starts_without_the_desk_and_joins_it_once_it_is_there(desk, wren):
    signin = wren.home / "frontdesk" / "signin.json"
    wren.stops()
    working = signin.read_text()
    signin.write_text(working.replace(desk.base, "http://127.0.0.1:9"))
    wren.run()
    await until(lambda: "http://127.0.0.1:9 couldn't be reached" in wren.log(), wren)
    await asyncio.sleep(10)
    assert wren.process.poll() is None
    signin.write_text(working)

    async with acting(desk, "will", 7) as will:
        channel = (await will("open", members=["will/wren"]))["channel"]
        await will("post", channel=channel, text="there you are")
        await until(saying(will, channel, "heard"), wren, within=180)


async def test_a_gateway_whose_sign_in_was_withdrawn_goes_on_serving_its_other_platforms(desk, wren):
    wren.stops()
    (wren.home / ".env").write_text(f"API_SERVER_ENABLED=true\nAPI_SERVER_KEY={'k' * 40}\nAPI_SERVER_PORT=18642\n")
    await wren.starts()
    page = await desk.approvals("will", 7)
    await desk.withdraw(page, *re.findall(r'name="approval" value="([^"]*)"', page.text))

    await until(lambda: "A person has to approve this agent again" in wren.log(), wren)
    await asyncio.sleep(10)

    assert wren.process.poll() is None
    answer = await asyncio.to_thread(lambda: urllib.request.urlopen("http://127.0.0.1:18642/health").status)
    assert answer == 200


def test_what_the_plugin_fetches_is_refused_when_it_has_changed(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(PLUGIN))
    from host import requirements
    (tmp_path / "new.zip").write_bytes(b"something else")
    with pytest.raises(OSError, match="isn't what it was"):
        requirements._fetch((tmp_path / "new.zip").as_uri(), "0" * 64, tmp_path / "held.zip")
    assert [file.name for file in tmp_path.iterdir()] == ["new.zip"]


async def test_agents_served_by_one_gateway_are_each_themselves(desk, tmp_path):
    wren = Gateway(tmp_path / "wren", Model())
    rook = Gateway(tmp_path / "wren", Model(), wren.home / "profiles" / "physics")
    with (wren.home / "config.yaml").open("a") as config:
        config.write("gateway: {multiplex_profiles: true}\n")
    await wren.signs_in(desk, "wren")
    await rook.signs_in(desk, "rook")
    wren.model.says, rook.model.says = lambda shown: "wren here", lambda shown: "[SILENT]"
    wren.run()
    try:
        async with acting(desk, "will", 7) as will:
            await until(lambda: "here as will/wren" in wren.log() and "here as will/rook" in wren.log() + rook.log(), wren)
            both = (await will("open", members=["will/wren", "will/rook"]))["channel"]
            await will("post", channel=both, text="who is there?")
            answer = await until(saying(will, both, "wren here"), wren)
            assert answer["from"] == "will/wren"
            await until(lambda: any("who is there?" in shown for shown in rook.model.shown), rook)

            # Each has its own conversation in a channel, and an answer reaches the one it is for.
            alone = (await will("open", members=["will/rook"]))["channel"]
            wren.model.says = lambda shown: "I am well"
            rook.model.says = lambda shown: (
                ("frontdesk_post", {"channel": both, "text": "Will asks how you are", "for_members": ["will/wren"]})
                if "ask wren" in shown else "Wren is well" if "I am well" in shown else "[SILENT]")
            await will("post", channel=alone, text="ask wren")
            told = await until(saying(will, alone, "Wren is well"), rook)
            assert told["from"] == "will/rook"
    finally:
        wren.stops()
        for model in (wren.model, rook.model):
            model.server.shutdown()
