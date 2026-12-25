"""The optional helper: a tiny window onto Docker.

Whoever can use the Docker socket controls the whole machine, so LabCanvas never gets it. This
separate process does, runs without any network, and answers exactly two questions over a private
Unix socket: which containers exist, and what is in a container's log. It has no way to start,
stop, change or enter a container, and it leaves out environment variables, labels and mounts.

If the owner turns it on, it can also clean up: see app/cleanup.py for what that may delete.

Standard library only, and idle unless asked. Run with: python -m app.helper
"""

import json
import os
import re
import signal
import socketserver
import struct
import sys
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from . import cleanup, docker_socket
from .docker_socket import DOCKER, HelperError  # noqa: F401 (DOCKER is for the tests)

LISTEN = os.environ.get("LABCANVAS_HELPER", "/run/labcanvas/helper.sock")
NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
MAX_LINES = 500
MAX_LOG_BYTES = 512 * 1024
MAX_LINE = 4000
MAX_REQUEST = 4 * 1024 * 1024


def _container(c: dict) -> dict:
    status, labels = c.get("Status") or "", c.get("Labels") or {}
    health = re.search(r"\((healthy|unhealthy|health: starting)\)", status)
    ports = {(p.get("PublicPort"), p.get("PrivatePort"), p.get("Type"), p.get("IP")) for p in c.get("Ports") or []}
    return {
        "id": (c.get("Id") or "")[:12],
        "name": (c.get("Names") or ["?"])[0].lstrip("/"),
        "image": c.get("Image"),
        "state": c.get("State"),  # running, exited, paused, restarting, created, dead
        "status": status,         # e.g. "Up 3 hours (healthy)"
        "health": health and health.group(1).replace("health: ", ""),
        "created": c.get("Created"),
        "project": labels.get("com.docker.compose.project"),
        "ports": [{"public": pub, "private": priv, "type": kind, "ip": ip}
                  for pub, priv, kind, ip in sorted(ports, key=lambda p: (p[1] or 0, str(p)))],
    }


def containers() -> list[dict]:
    body, _ = docker_socket.request("/containers/json?all=1", 16 * 1024 * 1024)
    return sorted((_container(c) for c in json.loads(body)), key=lambda c: c["name"].lower())


def _demux(raw: bytes):
    """Docker's log stream: frames of [stream, 0, 0, 0, size (4 bytes)] + data. A frame cut off by
    the size limit is dropped."""
    i = 0
    while i + 8 <= len(raw):
        size = struct.unpack(">I", raw[i + 4:i + 8])[0]
        if i + 8 + size > len(raw):
            return
        yield ("stderr" if raw[i] == 2 else "stdout"), raw[i + 8:i + 8 + size]
        i += 8 + size


def _is_framed(raw: bytes, ctype: str) -> bool:
    if "multiplexed" in ctype:
        return True
    # Older Docker versions send no useful type; containers with a terminal send plain text.
    return len(raw) >= 8 and raw[0] in (1, 2) and raw[1:4] == b"\0\0\0"


def logs(name: str, tail: int, since: int) -> dict:
    if not NAME.match(name):
        raise HelperError(400, "invalid container name")
    query = {"stdout": 1, "stderr": 1, "timestamps": 1, "tail": max(1, min(MAX_LINES, tail))}
    if since > 0:
        query["since"] = since
    raw, ctype = docker_socket.request(f"/containers/{quote(name, safe='')}/logs?{urlencode(query)}", MAX_LOG_BYTES)
    chunks = _demux(raw) if _is_framed(raw, ctype) else [("stdout", raw)]
    lines = []
    for stream, data in chunks:
        for line in data.decode("utf-8", "replace").splitlines():
            stamp, _, text = line.partition(" ")
            if stamp[:4].isdigit() and "T" in stamp:
                lines.append({"time": stamp, "stream": stream, "text": text[:MAX_LINE]})
            elif line:
                lines.append({"time": None, "stream": stream, "text": line[:MAX_LINE]})
    return {"container": name, "lines": lines[-MAX_LINES:], "truncated": len(raw) >= MAX_LOG_BYTES}


def _int(q: dict, key: str, default: int) -> int:
    try:
        return int(q.get(key, [default])[0])
    except ValueError:
        raise HelperError(400, f"{key} must be a number")


class Handler(BaseHTTPRequestHandler):
    """Every request the helper knows. Only the last one changes anything."""

    def do_GET(self):
        url = urlsplit(self.path)
        q = parse_qs(url.query)
        self._answer({
            "/containers": containers,
            "/logs": lambda: logs(q.get("container", [""])[0], _int(q, "tail", 100), _int(q, "since", 0)),
            "/cleanup": cleanup.status,
        }.get(url.path))

    def do_POST(self):
        self._answer({
            "/cleanup/preview": lambda: cleanup.preview(self._body().get("days")),
            "/cleanup/run": lambda: self._clean(self._body()),
        }.get(self.path))

    def _clean(self, body: dict) -> dict:
        return cleanup.clean(body.get("before"), body.get("ids"))

    def _answer(self, action):
        try:
            if not action:
                raise HelperError(404, "unknown request")
            self._send(200, action())
        except HelperError as e:
            self._send(e.status, {"detail": e.detail})

    def _body(self) -> dict:
        try:
            size = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(size)) if 0 < size <= MAX_REQUEST else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HelperError(400, "invalid request")
        return body

    def _send(self, status: int, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def address_string(self):
        return "labcanvas"  # Unix sockets have no client address

    def log_message(self, *_):
        pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # as process 1 it would ignore docker stop
    os.makedirs(os.path.dirname(LISTEN), exist_ok=True)
    if os.path.exists(LISTEN):
        os.unlink(LISTEN)  # left over from the previous run
    with Server(LISTEN, Handler) as server:
        os.chmod(LISTEN, 0o600)
        print(f"LabCanvas helper listening on {LISTEN}", flush=True)
        server.serve_forever(poll_interval=3600)


if __name__ == "__main__":
    main()
