"""How the helper talks to Docker. Only app/helper.py and app/cleanup.py use this; LabCanvas itself
never has the Docker socket."""

import http.client
import os
import socket

DOCKER = os.environ.get("LABCANVAS_DOCKER_SOCKET", "/var/run/docker.sock")


class HelperError(Exception):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail


class _Connection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(DOCKER)


def request(path: str, limit: int = 32 * 1024 * 1024, method: str = "GET", timeout: float = 8) -> tuple[bytes, str]:
    conn = _Connection("docker", timeout=timeout)
    try:
        conn.request(method, path)
        r = conn.getresponse()
        body = r.read(limit)
        if r.status == 404:
            raise HelperError(404, "container not found" if path.startswith("/containers/") else "not found")
        if r.status >= 400:
            raise HelperError(409 if r.status == 409 else 502, f"Docker answered with error {r.status}")
        return body, r.headers.get("Content-Type", "")
    except (OSError, http.client.HTTPException) as e:
        raise HelperError(502, f"the helper can't reach Docker ({type(e).__name__})")
    finally:
        conn.close()
