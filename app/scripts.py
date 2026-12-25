"""LabCanvas's side of the script runner (app/runner.py).

Starts and stops the scripts the user turned on, and answers what they ask for: publishing values
that widgets can show, and requests to the hosts and secrets the user allowed. The runner connects
to a private Unix socket; LabCanvas never runs a script itself.
"""

import asyncio
import json
import os
import re
import socket
import threading
import time
from collections import deque
from contextlib import closing

from . import store
from .proxy import ProxyError, proxy_request

SOCKET = os.environ.get("LABCANVAS_SCRIPTS", "/run/labcanvas-scripts/app.sock")
MAX_ALWAYS = 8        # scripts that keep running
MAX_SECONDS = 300     # for a scheduled script
LOG_LINES = 200
MAX_MESSAGE = 4 * 1024 * 1024
MAX_VALUE = 64 * 1024
MAX_NAMES = 50        # per script
NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
FIRST_RETRY, LAST_RETRY, STEADY = 5, 300, 600  # seconds; after STEADY seconds without a crash it starts over

on_connect = lambda: None  # noqa: E731 (tasks.py puts tasks.sync here)

_lock = threading.RLock()
_link: "Link | None" = None
_runs: dict[int, "Run"] = {}
_always: dict[str, dict] = {}  # task id -> {run, version, retry, next, log, error}
_seq = int(time.time() * 1000)
_values: dict[str, dict] | None = None  # name -> {task_id, value, time}
_dirty: set[str] = set()


class ScriptError(Exception):
    pass


class Run:
    def __init__(self, task: dict, log: deque):
        global _seq
        _seq += 1
        self.id, self.task, self.log = _seq, task, log
        self.started, self.done, self.code = time.time(), threading.Event(), None

    def add(self, text: str):
        self.log.append({"time": time.time(), "text": text})


# ---------- the connection ----------

class Link:
    def __init__(self, sock: socket.socket):
        self.sock, self.devices = sock, None
        self.lock = threading.Lock()

    def send(self, message: dict):
        with self.lock:
            try:
                self.sock.sendall(json.dumps(message).encode() + b"\n")
            except OSError:
                self.close()

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def serve(self):
        global _link
        try:
            with self.sock.makefile("rb") as lines:
                while line := lines.readline(MAX_MESSAGE):
                    self._handle(json.loads(line))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        finally:
            with _lock:
                if _link is self:
                    _link = None
                    for run in list(_runs.values()):
                        run.add("the script runner stopped")
                        _finished(run, None)
            self.sock.close()

    def _handle(self, m: dict):
        global _link
        if "devices" in m:
            self.devices = [str(d) for d in m["devices"]][:100]
            with _lock:
                old, _link = _link, self
                for run in list(_runs.values()):
                    _finished(run, None)
            if old:
                old.close()
            on_connect()
            return
        run = _runs.get(m.get("log") or m.get("call") or m.get("exit"))
        if not run:
            return
        if "log" in m:
            run.add(str(m["text"])[:2000])
        elif "call" in m:
            threading.Thread(target=self._answer, args=(run, m["data"]), daemon=True).start()
        else:
            with _lock:
                _finished(run, m["code"])

    def _answer(self, run: Run, data: dict):
        try:
            result = {"result": _call(run.task, data)}
        except (ScriptError, ProxyError) as e:
            result = {"error": getattr(e, "detail", None) or str(e)}
        except Exception as e:  # network trouble. The message could contain a URL with a secret in it
            result = {"error": f"request failed: {type(e).__name__}"}
        self.send({"reply": run.id, "data": result})


def listen():
    """Wait for the runner. Without one, this costs nothing."""
    folder = os.path.dirname(SOCKET)
    if not os.path.isdir(folder):
        return
    if os.path.exists(SOCKET):
        os.unlink(SOCKET)  # left over from the previous run
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(SOCKET)
    os.chmod(SOCKET, 0o600)
    server.listen(2)

    def accept():
        while True:
            sock, _ = server.accept()
            threading.Thread(target=Link(sock).serve, daemon=True).start()
    threading.Thread(target=accept, daemon=True).start()


def runner() -> dict:
    link = _link
    return {"connected": link is not None, "devices": link.devices if link else []}


# ---------- running ----------

def _start(task: dict, log: deque) -> Run:
    run = Run(task, log)
    _runs[run.id] = run
    _link.send({"start": run.id, "code": task["spec"]["code"], "devices": task["spec"]["devices"]})
    return run


def _stop(run: Run):
    if _link:
        _link.send({"stop": run.id})


def _finished(run: Run, code: int | None):
    """Holds _lock."""
    if not _runs.pop(run.id, None):
        return
    run.code = code
    run.done.set()
    a = _always.get(run.task["id"])
    if a and a["run"] is run:
        a["run"] = None
        if _link:
            if time.time() - run.started > STEADY:
                a["retry"] = FIRST_RETRY
            run.add(f"the script ended (code {code}); starting again in {a['retry']} s")
            a["next"] = time.time() + a["retry"]
            timer = threading.Timer(a["retry"], lambda: on_connect())
            timer.daemon = True
            timer.start()
            a["retry"] = min(LAST_RETRY, a["retry"] * 2)


def reconcile(wanted: list[dict], on: set[str], existing: set[str]):
    """Keep exactly these tasks running. `on`: versions of all tasks that are on. `existing`: ids of
    all tasks, for tidying up after deleted ones."""
    with _lock:
        by_id = {t["id"]: t for t in wanted[:MAX_ALWAYS]}
        for tid, a in list(_always.items()):
            if tid not in by_id or by_id[tid]["version"] != a["version"]:
                if a["run"]:
                    _stop(a["run"])
                del _always[tid]
        for run in list(_runs.values()):  # a scheduled script that was changed, turned off or deleted
            if run.task["version"] not in on:
                _stop(run)
        for tid, t in by_id.items():
            a = _always.setdefault(tid, {"run": None, "version": t["version"], "retry": FIRST_RETRY, "next": 0,
                                         "log": deque(maxlen=LOG_LINES)})
            if _link and not a["run"] and time.time() >= a["next"] - 0.1:
                a["run"] = _start(t, a["log"])
        values = _load()
        for name in [n for n, v in values.items() if v["task_id"] not in existing]:
            del values[name]
            _dirty.add(name)


def status(tid: str) -> dict | None:
    """Of a script that keeps running."""
    a = _always.get(tid)
    if not a:
        return None
    state = "running" if a["run"] else "waiting" if _link else "no-runner"
    return {"state": state, "since": a["run"].started if a["run"] else None, "log": list(a["log"])}


def run_once(task: dict) -> tuple[bool, str, dict]:
    """A scheduled script: run it and wait."""
    with _lock:
        if not _link:
            raise ScriptError("The script runner isn't running. See “Scripts” in the LabCanvas README.")
        run = _start(task, deque(maxlen=LOG_LINES))
    in_time = run.done.wait(MAX_SECONDS)
    if not in_time:
        _stop(run)
        run.done.wait(10)
    detail = {"log": list(run.log)}
    if not in_time:
        return False, f"Stopped after {MAX_SECONDS // 60} minutes", detail
    if run.code == 0:
        return True, (run.log[-1]["text"][:200] if run.log else "Done"), detail
    return False, (run.log[-1]["text"][:200] if run.log else f"The script failed (code {run.code})"), detail


# ---------- what scripts can ask for ----------

def _call(task: dict, data: dict):
    op = data.get("op")
    if op == "publish":
        return publish(task["id"], data.get("name"), data.get("value"))
    if op == "read":
        v = _load().get(data.get("name")) if isinstance(data.get("name"), str) else None
        return v and {"value": v["value"], "time": v["time"]}
    if op == "fetch":
        names = task["spec"]["secrets"]
        with closing(store.db()) as c:
            secrets = {r["name"]: r["value"] for r in c.execute("SELECT name, value FROM secrets") if r["name"] in names}
        headers = data.get("headers")
        req = {**{k: data.get(k) for k in ("url", "method", "body")}, "headers": headers if isinstance(headers, dict) else {}}
        return asyncio.run(proxy_request(req, {"hosts": task["spec"]["hosts"], "secrets": names}, secrets))
    raise ScriptError("unknown request")


def _load() -> dict:
    global _values
    with _lock:
        if _values is None:
            with closing(store.db()) as c:
                _values = {r["name"]: {"task_id": r["task_id"], "value": json.loads(r["value"]), "time": r["time"]}
                           for r in c.execute("SELECT * FROM published")}
        return _values


def publish(tid: str, name, value):
    if not isinstance(name, str) or not NAME.match(name):
        raise ScriptError("a published name needs letters, digits, dashes, dots or underscores (at most 64)")
    if len(json.dumps(value)) > MAX_VALUE:
        raise ScriptError("a published value is limited to 64 KB")
    with _lock:
        values = _load()
        old = values.get(name)
        if old and old["task_id"] != tid:
            raise ScriptError(f"another script already publishes {name!r}")
        if not old and sum(v["task_id"] == tid for v in values.values()) >= MAX_NAMES:
            raise ScriptError(f"a script can publish at most {MAX_NAMES} names")
        values[name] = {"task_id": tid, "value": value, "time": time.time()}
        _dirty.add(name)


def published(names: list[str]) -> dict:
    values = _load()
    return {n: {"value": values[n]["value"], "time": values[n]["time"]} if n in values else None for n in names}


def names(tid: str) -> list[str]:
    with _lock:
        return sorted(n for n, v in _load().items() if v["task_id"] == tid)


def flush():
    """Values live in memory and are written once a minute: a sensor script shouldn't wear out an SD card."""
    with _lock:
        if not _dirty:
            return
        with closing(store.db()) as c:
            for name in _dirty:
                v = _values.get(name)
                if v:
                    c.execute("INSERT OR REPLACE INTO published VALUES (?,?,?,?)", (name, v["task_id"], json.dumps(v["value"]), v["time"]))
                else:
                    c.execute("DELETE FROM published WHERE name=?", (name,))
            c.commit()
        _dirty.clear()
