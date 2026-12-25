"""Runs one script. app/runner.py starts this file in a process of its own, as a user of its own.

Before the script's code runs, the process gives up what it doesn't need, for good: it can't start
other processes or threads, can't write files, and gets a fixed amount of memory. These are limits
of the kernel for this one process, so they also work where containers can't be limited.

Standard library only: it doesn't share anything with LabCanvas.
"""

import json
import os
import resource
import socket
import sys
import time
import traceback
import types

MB = 1024 * 1024
LIMITS = {  # hard limits: the script can't raise them again
    "RLIMIT_NPROC": 1,           # this process only
    "RLIMIT_FSIZE": 0,           # no files
    "RLIMIT_NOFILE": 32,
    "RLIMIT_CORE": 0,
    "RLIMIT_MEMLOCK": 0,
    "RLIMIT_MSGQUEUE": 0,
}  # RLIMIT_DATA is the memory it can use; RLIMIT_AS also covers shared memory, which DATA leaves out


class CanvasError(Exception):
    pass


class Response:
    def __init__(self, r: dict):
        self.status, self.headers, self._r = r["status"], r["headers"], r
        self.ok = 200 <= self.status < 300

    @property
    def content(self) -> bytes:
        import base64
        return base64.b64decode(self._r["bodyBase64"]) if "bodyBase64" in self._r else self._r["body"].encode()

    @property
    def text(self) -> str:
        return self._r["body"] if "body" in self._r else self.content.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.text)


class Canvas(types.ModuleType):
    """`import canvas` in a script. Every call is answered by LabCanvas, which checks permissions."""

    def __init__(self, sock: socket.socket):
        super().__init__("canvas")
        self._out, self._in = sock.makefile("w"), sock.makefile("r")
        self.Error = CanvasError

    def _call(self, op: str, **args):
        self._out.write(json.dumps({"op": op, **args}) + "\n")
        self._out.flush()
        line = self._in.readline()
        if not line:
            sys.exit(0)
        r = json.loads(line)
        if "error" in r:
            raise CanvasError(r["error"])
        return r["result"]

    def publish(self, name: str, value):
        """Make a value (anything JSON can hold) available to widgets."""
        self._call("publish", name=name, value=value)

    def read(self, name: str, default=None):
        """The last value published under this name, also from before a restart."""
        r = self._call("read", name=name)
        return default if r is None else r["value"]

    def fetch(self, url: str, method: str = "GET", headers: dict | None = None, body=None, json=None) -> Response:
        """An HTTP request to an allowed host. "{{secret.NAME}}" is filled in by LabCanvas."""
        headers = dict(headers or {})
        if json is not None:
            from json import dumps
            body = dumps(json)
            headers.setdefault("Content-Type", "application/json")
        return Response(self._call("fetch", url=str(url), method=method, headers=headers, body=body))


def limit(memory: int):
    os.nice(10)
    for name, value in {**LIMITS, "RLIMIT_DATA": memory, "RLIMIT_AS": memory + 160 * MB, "RLIMIT_STACK": 8 * MB}.items():
        if hasattr(resource, name):
            resource.setrlimit(getattr(resource, name), (value, value))


def main():
    sock = socket.socket(fileno=int(sys.argv[1]))
    canvas = Canvas(sock)
    job = json.loads(canvas._in.readline())
    if job["limits"]:
        limit(job["memory"])
    sys.modules["canvas"] = canvas
    module = types.ModuleType("__main__")
    sys.modules["__main__"] = module
    module.__dict__.update(canvas=canvas, time=time)
    try:
        exec(compile(job["code"], "script", "exec"), module.__dict__)
    except SystemExit:
        raise
    except MemoryError:
        module.__dict__.clear()  # make room for the message
        print(f"MemoryError: a script can use at most {job['memory'] // MB} MB", file=sys.stderr)
        sys.exit(1)
    except BaseException as e:
        tb = e.__traceback__
        while tb and tb.tb_frame.f_code.co_filename != "script":
            tb = tb.tb_next
        traceback.print_exception(type(e), e, tb)
        sys.exit(1)


if __name__ == "__main__":
    main()
