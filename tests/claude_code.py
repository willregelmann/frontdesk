"""Stands in for Claude Code: one process running one session at a time with the plugin loaded from its own files.

It reads an order a line from stdin, as JSON, and answers each on stdout. What starts a turn, from the plugin's monitor or a hook waiting
in the background, is passed on as it comes. Claude Code's own docs are what it follows: which environment each of the plugin's processes gets, that
every one is its child, and that a hook alone is told when the session changes. A session is a
person's at a terminal, an app's that runs Claude Code for them, or `claude -p`, and only the first has the plugin's
monitor. From a trial of 2.1.353: a hook left waiting since SessionStart keeps the first turn of an app's session from
ever beginning.
"""

import json
import os
import re
import subprocess
import sys
import threading
import uuid
from pathlib import Path

plugin, data = Path(sys.argv[1]), sys.argv[2]
paths = {"${CLAUDE_PLUGIN_ROOT}": str(plugin), "${CLAUDE_PLUGIN_DATA}": data}
writing = threading.Lock()
listening: list[subprocess.Popen] = []    # the plugin's monitor, and hooks waiting in the background


def substituted(text: str) -> str:
    return re.sub(r"\$\{CLAUDE_PLUGIN_(ROOT|DATA)\}", lambda path: paths[path[0]], text)


def say(**what) -> None:
    with writing:
        print(json.dumps(what), flush=True)


class Session:
    def __init__(self, id: str) -> None:
        self.id = id
        self.environment = {**os.environ, "CLAUDE_CODE_SESSION_ID": id}
        self.hook_environment = {**self.environment, "CLAUDE_PID": str(os.getpid())}   # a monitor's as well
        self.hooks = json.loads((plugin / "hooks/hooks.json").read_text())["hooks"]

    def hook(self, event: str, **given) -> dict:
        """Run the hooks for an event. Returns what they gave back, without waiting for those in the background."""
        [[hook, *background]] = [group["hooks"] for group in self.hooks[event]]
        for waiting in background:
            assert waiting["asyncRewake"] and event != "SessionStart"
            threading.Thread(target=self._wait_for, args=(waiting,), daemon=True).start()
        ran = subprocess.run([substituted(part) for part in [hook["command"], *hook["args"]]], text=True,
                             capture_output=True, env=self.hook_environment,
                             input=json.dumps({"session_id": self.id, "hook_event_name": event, "cwd": "/work/hearth",
                                               **given}))
        assert ran.returncode == 0 and not ran.stderr, ran.stderr
        given = json.loads(ran.stdout or "{}")
        return {"context": given.get("hookSpecificOutput", {}).get("additionalContext", ""),
                "notice": given.get("systemMessage", "")}


    def _wait_for(self, hook: dict) -> None:
        """A hook that ends with 2 starts a turn, which is shown what it said."""
        running = subprocess.Popen([substituted(part) for part in [hook["command"], *hook["args"]]], text=True,
                                   stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, env=self.hook_environment)
        listening.append(running)
        said = running.communicate()[1]
        if running.returncode == 2:
            say(line=said.strip())


class Tools:
    """The plugin's MCP server, as its client has it."""

    def __init__(self, environment: dict) -> None:
        server = json.loads((plugin / ".mcp.json").read_text())["mcpServers"]["desk"]
        self.server = subprocess.Popen([substituted(part) for part in [server["command"], *server["args"]]], text=True,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=environment)
        self.ids = iter(range(1, 10**6))
        self.announced = threading.Event()
        self.answers: dict[int, dict] = {}
        self.answered = threading.Condition()
        threading.Thread(target=self._hear, daemon=True).start()
        self.instructions = self.request("initialize", protocolVersion="2025-11-25", capabilities={},
                                         clientInfo={"name": "claude-code", "version": "0"})["instructions"]
        self.offered = self.request("tools/list")["tools"]

    def _hear(self) -> None:
        for line in self.server.stdout:
            message = json.loads(line)
            if message.get("method") == "notifications/tools/list_changed":
                self.announced.set()
            else:
                with self.answered:
                    self.answers[message["id"]] = message
                    self.answered.notify_all()

    def request(self, method: str, **params) -> dict:
        id = next(self.ids)
        print(json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params}), file=self.server.stdin,
              flush=True)
        with self.answered:
            assert self.answered.wait_for(lambda: id in self.answers, 30), f"{method} wasn't answered"
            return self.answers.pop(id)["result"]


def monitor(command: str, environment: dict) -> subprocess.Popen:
    """Run a command in the background, and pass on each line it prints."""
    def hear() -> None:
        for line in running.stdout:
            say(line=line.strip())

    running = subprocess.Popen(["/bin/sh", "-c", command], text=True, env=environment, stdout=subprocess.PIPE,
                               stdin=subprocess.DEVNULL)
    threading.Thread(target=hear, daemon=True).start()
    return running


def main() -> None:
    order = json.loads(sys.stdin.readline())
    os.environ["CLAUDE_CODE_ENTRYPOINT"] = {"terminal": "cli", "app": "orca", "-p": "sdk-cli"}[order["kind"]]
    session = Session(order["session"])
    started = session.hook("SessionStart", source=order["source"])
    tools = Tools(session.environment)
    if order["kind"] == "terminal":
        [declared] = json.loads((plugin / "monitors/monitors.json").read_text())
        listening.append(monitor(substituted(declared["command"]), session.hook_environment))
    say(answer=started)
    for line in sys.stdin:
        order = json.loads(line)
        match order["do"]:
            case "prompt":
                turn = str(uuid.uuid4())
                answer = session.hook("UserPromptSubmit", prompt=order["text"], prompt_id=turn)
            case "prompt during the turn":
                answer = session.hook("UserPromptSubmit", prompt=order["text"], prompt_id=turn)
            case "finish":
                answer = session.hook("Stop", prompt_id=turn)
            case "fail":
                answer = session.hook("StopFailure", prompt_id=turn, error="server_error")
            case "stop listening":
                for process in listening:
                    process.kill()
                answer = {"stopped": [process.wait() for process in listening]}
            case "listening":
                answer = {"processes": [process.pid for process in listening if process.poll() is None]}
            case "monitor":
                answer = {"process": monitor(order["command"], session.hook_environment).pid}
            case "clear":
                session.hook("SessionEnd", reason="clear")
                session = Session(str(uuid.uuid4()))
                answer = {"session": session.id, **session.hook("SessionStart", source="clear")}
            case "call":
                answer = tools.request("tools/call", name=order["tool"], arguments=order["arguments"])
            case "tools":
                answer = {"tools": tools.offered, "instructions": tools.instructions}
            case "wait for tools":
                assert tools.announced.wait(20), "no tools were announced"
                answer = {"tools": tools.request("tools/list")["tools"]}
        say(answer=answer)
    session.hook("SessionEnd", reason="other")


main()
