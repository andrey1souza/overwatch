"""How the daemon's socket is spoken: one JSON request a connection, as a line answered with a line, or as the body of
an HTTP POST answered over HTTP, for a host that can reach a Unix socket only by fetching over it.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import json
import socketserver
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from messages import status_part
from records import Report

# How long a changed request waits for a watcher to publish before it answers that none has, so its client asks again.
FOLLOW_SECONDS = 30.0

# What answers a request: the daemon's answer, from a JSON object to the JSON object it replies with.
Answer = Callable[[dict[str, object]], dict[str, object]]


class Server(socketserver.ThreadingUnixStreamServer):
    """The daemon's socket, holding the function that answers each request. A follower's changed request waits for
    a while, so stopping the daemon does not wait for the requests still open: their threads end with it."""

    daemon_threads = True
    block_on_close = False

    def __init__(self, path: Path, answer: Answer) -> None:
        assert not path.exists(), f"{path} already exists; unlink a stale socket before listening on it"
        self.answer = answer
        super().__init__(str(path), Answers)
        assert path.exists(), f"listening on {path} made no socket there"


class Answers(socketserver.StreamRequestHandler):
    """Reads one request from a client and writes the daemon's reply: a JSON line answered with a JSON line, or an
    HTTP POST whose body is that JSON, answered over HTTP, as a host that can only fetch over a socket asks."""

    def handle(self) -> None:
        server = self.server
        assert isinstance(server, Server), f"answers came through {type(server).__name__}, not the daemon's Server"
        line = self.rfile.readline()
        http = line.startswith(b"POST ")
        body = self.http_body() if http else line
        try:
            request = json.loads(body or b"{}")
        except json.JSONDecodeError as error:
            request = {"op": f"unreadable request: {error}"}
        unreadable = not isinstance(request, dict) or str(request.get("op", "")).startswith("unreadable request")
        reply = server.answer(request if isinstance(request, dict) else {"op": repr(request)})
        assert isinstance(reply, dict), f"the daemon replied {reply!r}, not an object"
        payload = json.dumps(reply).encode()
        if http:
            status = b"400 Bad Request" if unreadable else b"200 OK"
            self.wfile.write(b"HTTP/1.1 " + status + b"\r\nContent-Type: application/json\r\nContent-Length: "
                             + str(len(payload)).encode() + b"\r\nConnection: close\r\n\r\n" + payload)
        else:
            self.wfile.write(payload + b"\n")

    def http_body(self) -> bytes:
        """The body of the HTTP request whose request line was just read: its headers read past, then as many bytes as
        its Content-Length gives; none when it gives none."""
        length = 0
        while (header := self.rfile.readline()) not in (b"\r\n", b"\n", b""):
            name, _, value = header.decode("latin-1").partition(":")
            if name.strip().lower() == "content-length" and value.strip().isdigit():
                length = int(value.strip())
        assert length >= 0, f"an HTTP request gave Content-Length {length}"
        body = self.rfile.read(length) if length else b""
        assert len(body) <= length, f"read {len(body)} bytes of a {length}-byte body"
        return body


def reports_reply(reports: list[Report], watchers: int) -> dict[str, object]:
    """The reply giving reports, from watchers checks, to a client: each report, and each one's status line."""
    assert watchers >= 0, f"a reply counts {watchers} watchers"
    reply: dict[str, object] = {"reports": [asdict(report) for report in reports],
                                "statuses": [f"overwatch {status_part(report)}" for report in reports], "watchers": watchers}
    assert len(reply["statuses"]) == len(reports), f"{len(reports)} reports were given {len(reply['statuses'])} status lines"
    return reply


def waiting_problem(since: object, wait: object) -> str | None:
    """Why a client cannot wait for reports after generation since for wait seconds, as it asked; None when it can."""
    if isinstance(since, bool) or not isinstance(since, int) or since < 0:
        return f"a follower asked since {since!r}; give the generation the last reply gave, or 0"
    if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not 0 < wait <= FOLLOW_SECONDS:
        return f"a follower asked to wait {wait!r}s; give a positive number of seconds up to {FOLLOW_SECONDS:g}"
    assert since >= 0, f"since {since} passed the check for a generation"
    assert wait <= FOLLOW_SECONDS, f"wait {wait} passed the check for at most {FOLLOW_SECONDS}s"
    return None
