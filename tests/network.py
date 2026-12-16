"""What lies between a program and the desk, where a test can lose or damage what passes. A program goes through it when
``http_proxy`` is its address."""

import http.client
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


class Network:
    def __init__(self) -> None:
        self.rule = lambda what, arguments: None    # for a request: None, or "lose" it, or "cut" or "garble" its answer
        self.asked: list[tuple[float, str, dict]] = []    # when, the tool or method or path, and a tool's arguments
        self.streams: set[socket.socket] = set()    # the desk's end of those open now
        network = self

        class Passing(BaseHTTPRequestHandler):
            def do_GET(self):
                network._pass(self, b"")

            def do_POST(self):
                network._pass(self, self.rfile.read(int(self.headers["content-length"])))

            def log_message(self, *_):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Passing)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.address = f"http://127.0.0.1:{self._server.server_address[1]}"

    def count(self, what: str | None = None, since: float = 0) -> int:
        return sum(at >= since and what in (None, asked) for at, asked, _ in self.asked)

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        for stream in list(self.streams):
            stream.shutdown(socket.SHUT_RDWR)    # or the desk would go on holding them

    @staticmethod
    def _end_with(program: socket.socket, stream: socket.socket) -> None:
        """End a stream as soon as the program it is for does."""
        try:
            program.recv(1)
            stream.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass    # it has ended already

    def _pass(self, request: BaseHTTPRequestHandler, sent: bytes) -> None:
        to = urlsplit(request.path)
        called = json.loads(sent) if to.path == "/mcp" else {}
        params = called.get("params", {})
        what = params["name"] if called.get("method") == "tools/call" else called.get("method", to.path)
        self.asked.append((time.time(), what, params.get("arguments", {})))
        fate = self.rule(what, params.get("arguments", {}))
        if fate == "lose":
            return
        desk = http.client.HTTPConnection(to.netloc)
        desk.request(request.command, to._replace(scheme="", netloc="").geturl(), sent,
                     {name: value for name, value in request.headers.items() if name.lower() != "connection"})
        answer = desk.getresponse()
        request.send_response(answer.status)
        request.send_header("Content-Type", answer.headers.get("content-type", ""))
        if what == "events/stream" and "event-stream" in answer.headers["content-type"]:
            request.end_headers()
            stream = desk.sock or answer.fp.raw._sock
            self.streams.add(stream)
            threading.Thread(target=self._end_with, args=(request.connection, stream), daemon=True).start()
            try:
                while part := answer.read1():
                    request.wfile.write(part)
            except OSError:
                pass
            finally:
                self.streams.discard(stream)
                answer.close()
            return
        body = b'{"result": 1}' if fate == "garble" else answer.read()
        request.send_header("Content-Length", str(len(body)))
        request.end_headers()
        request.wfile.write(body[:len(body) // 2] if fate == "cut" else body)
