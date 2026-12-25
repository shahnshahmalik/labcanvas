"""The optional script runner: a separate container that runs the scripts the user turned on.

It has no network, no Docker socket and no access to LabCanvas's data. It connects to LabCanvas over a
private Unix socket and waits to be told which scripts to run. Each script gets a process and a user
of its own (app/script_host.py), and can only reach the outside through LabCanvas, which checks
every request, and through the devices it was allowed to use.

Messages are JSON lines.
  from LabCanvas:  {start, code, devices}  {stop}  {reply, data}
  to LabCanvas:    {devices}  {log, text}  {call, data}  {exit, code}
where start, stop, reply, log, call and exit hold the number of the run.

Standard library only, and idle unless a script runs. Run with: python -m app.runner
"""

import itertools
import json
import os
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

APP = os.environ.get("LABCANVAS_SCRIPTS", "/run/labcanvas-scripts/app.sock")
HOST = str(Path(__file__).parent / "script_host.py")
MEMORY = 96 * 1024 * 1024
MAX_LINE = 2000
MAX_CALL = 256 * 1024
LINES_PER_SECOND = 50
FIRST_USER, USERS, FIRST_GROUP = 20000, 40000, 65000
# In every container, or never a script's business. Disks (block devices) are always left out.
NOT_HARDWARE = {"null", "zero", "full", "random", "urandom", "tty", "console", "ptmx", "mem", "kmem", "port", "kmsg", "fuse"}


def devices() -> list[str]:
    """The hardware that was passed to this container."""
    found = []
    for folder, folders, files in os.walk("/dev"):
        folders[:] = [f for f in folders if f not in ("pts", "shm", "mqueue", "fd")]
        for name in files:
            path = os.path.join(folder, name)
            try:
                if stat.S_ISCHR(os.lstat(path).st_mode) and name not in NOT_HARDWARE:
                    found.append(path)
            except OSError:
                pass
    return sorted(found)


class Script:
    def __init__(self, runner: "Runner", run: int, code: str, allowed: list[str]):
        self.runner, self.run = runner, run
        self.waiting = False  # for a reply
        ours, theirs = socket.socketpair()
        # A script that doesn't read its replies must not hold up the others.
        ours.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("ll", 5, 0))
        user = {}
        if runner.isolate:
            uid = FIRST_USER + next(runner.users) % USERS
            user = {"user": uid, "group": uid, "extra_groups": [runner.groups[d] for d in allowed if d in runner.groups]}
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-I", "-u", HOST, str(theirs.fileno())], pass_fds=[theirs.fileno()], cwd="/",
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}, **user)
        except BaseException:
            ours.close()
            raise
        finally:
            theirs.close()
        self.sock = ours
        runner.scripts[run] = self
        self.reply({"code": code, "memory": MEMORY, "limits": runner.isolate})
        for target in (self._calls, self._output):
            threading.Thread(target=target, daemon=True).start()

    def reply(self, data):
        self.waiting = False
        try:
            self.sock.sendall(json.dumps(data).encode() + b"\n")
        except OSError:
            self.stop()

    def stop(self):
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def _calls(self):
        with self.sock.makefile("rb") as lines:
            try:
                while line := lines.readline(MAX_CALL):
                    data = json.loads(line)
                    if self.waiting or not isinstance(data, dict):
                        break
                    self.waiting = True
                    self.runner.send({"call": self.run, "data": data})
                else:
                    return  # it ended by itself
            except (OSError, ValueError):
                pass
        self.runner.send({"log": self.run, "text": "stopped: invalid or oversized message (the limit is 256 KB)"})
        self.stop()

    def _output(self):
        second, count = 0, 0
        while line := self.process.stdout.readline(MAX_LINE):
            now = int(time.monotonic())
            second, count = now, (count + 1 if now == second else 1)
            if count <= LINES_PER_SECOND:
                text = line.decode("utf-8", "replace").rstrip("\r\n")
                self.runner.send({"log": self.run, "text": text if count < LINES_PER_SECOND else "(more lines were dropped)"})
        code = self.process.wait()
        self.process.stdout.close()
        self.sock.close()
        self.runner.ended(self, code)


class Runner:
    """One connection to LabCanvas. Everything stops when it breaks."""

    def __init__(self, sock: socket.socket, isolate: bool = True):
        self.sock, self.isolate = sock, isolate
        self.scripts: dict[int, Script] = {}
        self.users, self.groups = itertools.count(), {}
        self.lock = threading.Lock()
        self.devices = devices()
        if isolate:
            for i, path in enumerate(self.devices):  # one group for each device; only changes this container's /dev
                os.chown(path, 0, FIRST_GROUP + i)
                os.chmod(path, 0o660)
                self.groups[path] = FIRST_GROUP + i

    def send(self, message: dict):
        with self.lock:
            try:
                self.sock.sendall(json.dumps(message).encode() + b"\n")
            except OSError:
                pass  # serve() notices

    def ended(self, script: Script, code: int):
        self.scripts.pop(script.run, None)
        self.send({"exit": script.run, "code": code})

    def serve(self):
        self.send({"devices": self.devices})
        try:
            with self.sock.makefile("rb") as lines:
                for line in lines:
                    self._handle(json.loads(line))
        except (OSError, ValueError):
            pass
        finally:
            for script in list(self.scripts.values()):
                script.stop()
            self.sock.close()

    def _handle(self, m: dict):
        if "start" in m:
            try:
                Script(self, m["start"], m["code"], m["devices"])
            except (OSError, subprocess.SubprocessError) as e:
                self.send({"log": m["start"], "text": f"could not start: {e}"})
                self.send({"exit": m["start"], "code": 1})
        elif script := self.scripts.get(m.get("stop", m.get("reply"))):
            script.stop() if "stop" in m else script.reply(m["data"])


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if os.geteuid() != 0:
        sys.exit("The runner has to start as root in its container, to give every script a user of its own.")
    threading.stack_size(256 * 1024)
    print("LabCanvas script runner started", flush=True)
    wait = 1
    while True:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(APP)
        except OSError:  # LabCanvas isn't up yet
            sock.close()
            time.sleep(wait)
            wait = min(30, wait * 2)
            continue
        wait = 1
        Runner(sock).serve()
        time.sleep(1)


if __name__ == "__main__":
    main()
