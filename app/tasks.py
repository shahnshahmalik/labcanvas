"""Scheduled tasks: LabCanvas's own crons.

There are three kinds, and none can run a command on the server:
  cleanup  asks the helper to delete old build cache, images and logs (rules: app/cleanup.py)
  request  calls a URL, e.g. a webhook or a health check
  script   Python code that runs in the separate script runner (app/runner.py), on a schedule or always

A task only runs after the owner turned it on, and that covers exactly the version they saw: any
change to what it does or when turns it off again. The AI can write tasks, but not turn them on, and
it can't start a cleanup.
"""

import asyncio
import hashlib
import json
import queue
import re
import threading
import time
import uuid
from contextlib import closing
from urllib.parse import urlsplit

from . import cleanup, cron, helper_client, scripts, store
from .proxy import METHODS, SECRET_RE, ProxyError, proxy_request
from .store import StoreError

KINDS = ("cleanup", "request", "script")
ALWAYS = "always"  # the schedule of a script that keeps running
MAX_SCRIPT = 64 * 1024
MAX_TASKS = 50
DEVICE = re.compile(r"^/dev/[a-zA-Z0-9/_.:-]{1,80}$")
MAX_RUNS = 200
MAX_LISTED = 500  # deleted things remembered for each run
MAX_LATE = 5  # minutes a busy machine can lag behind without a run being skipped

_running = threading.Lock()  # one at a time
_queue: queue.SimpleQueue = queue.SimpleQueue()
_waiting: set[str] = set()  # ids in the queue or running from it


# ---------- validation ----------

def _cleanup_spec(spec: dict) -> dict:
    days = spec.get("days")
    if not isinstance(days, dict) or not days:
        raise StoreError(f"a cleanup needs days, e.g. {{\"build-cache\": 7}}; targets: {', '.join(cleanup.TARGETS)}")
    for target, n in days.items():
        if target not in cleanup.TARGETS:
            raise StoreError(f"cleanup can't touch {str(target)[:40]!r}; targets: {', '.join(cleanup.TARGETS)}")
        if type(n) is not int or not cleanup.MIN_DAYS <= n <= cleanup.MAX_DAYS:
            raise StoreError(f"{target}: days must be a whole number from {cleanup.MIN_DAYS} to {cleanup.MAX_DAYS}")
    return {"days": {t: days[t] for t in cleanup.TARGETS if t in days}}


def _request_spec(spec: dict) -> dict:
    url, method = str(spec.get("url") or "").strip(), str(spec.get("method") or "GET").upper()
    if method not in METHODS:
        raise StoreError(f"method must be one of {', '.join(sorted(METHODS))}")
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname, parts.port
    except ValueError:
        raise StoreError("the URL is not valid")
    if parts.scheme not in ("http", "https") or not host or len(url) > 2000 or parts.username or parts.password:
        raise StoreError("a request needs a URL that starts with http:// or https://")
    if "{" in parts.netloc or not store.HOST_PATTERN.match(_host(url)):
        raise StoreError("the host name in the URL is not valid")
    headers = spec.get("headers") or {}
    if not isinstance(headers, dict) or len(headers) > 20:
        raise StoreError("headers must be an object with at most 20 entries")
    out = {"method": method, "url": url, "headers": {str(k)[:100]: str(v)[:2000] for k, v in headers.items()}}
    if spec.get("body") not in (None, ""):
        out["body"] = spec["body"] if isinstance(spec["body"], str) else json.dumps(spec["body"])
        if len(out["body"]) > 16384:
            raise StoreError("the body is limited to 16 KB")
    return out


def _script_spec(spec: dict) -> dict:
    code = spec.get("code")
    if not isinstance(code, str) or not code.strip():
        raise StoreError("a script needs code")
    if len(code) > MAX_SCRIPT:
        raise StoreError("a script is limited to 64 KB")
    if store.HIDDEN.search(code):
        raise StoreError("the code contains invisible characters that can make it look different from what it does")
    try:
        compile(code, "script", "exec")  # only checks the syntax
    except SyntaxError as e:
        raise StoreError(f"line {e.lineno}: {e.msg}")
    except (ValueError, RecursionError, MemoryError):
        raise StoreError("this isn't valid Python code")
    lists = {}
    for key in ("hosts", "secrets", "devices"):
        values = spec.get(key) or []
        if not isinstance(values, list) or len(values) > 20:
            raise StoreError(f"{key} must be a list of at most 20")
        lists[key] = sorted({str(v).strip() for v in values if str(v).strip()})
    lists["hosts"] = store.validate_manifest({"permissions": {"hosts": lists["hosts"], "secrets": lists["secrets"]}}, "x")["permissions"]["hosts"]
    for d in lists["devices"]:
        if not DEVICE.match(d) or ".." in d:
            raise StoreError(f"{d[:60]!r} is not a device; use e.g. /dev/gpiochip0 or /dev/i2c-1")
    return {"code": code, **lists}


def _host(url: str) -> str:
    parts = urlsplit(url)
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"{host}:{parts.port}" if parts.port else host


def permissions(kind: str, spec: dict) -> dict:
    """What a request may use: the host of its URL and the secrets it names. Shown before turning it on."""
    if kind == "script":
        return {k: spec[k] for k in ("hosts", "secrets", "devices")}
    if kind == "cleanup":
        return {"hosts": [], "secrets": []}
    return {"hosts": [_host(spec["url"])], "secrets": sorted(set(SECRET_RE.findall(json.dumps(spec))))}


def _version(kind, spec, schedule, tz) -> str:
    return hashlib.sha256(json.dumps([kind, spec, schedule, tz], sort_keys=True).encode()).hexdigest()


# ---------- stored tasks ----------

def _task(r) -> dict:
    t = {k: r[k] for k in ("id", "title", "kind", "schedule", "tz")}
    t["spec"] = json.loads(r["spec"])
    t["version"] = _version(t["kind"], t["spec"], t["schedule"], t["tz"])
    t["on"] = r["approved"] == t["version"]
    t["origin"] = json.loads(r["origin"]) if r["origin"] else None  # where it was installed from
    return t


def get(c, tid: str) -> dict:
    r = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not r:
        raise StoreError("task not found")
    return _task(r)


def listing(c) -> list[dict]:
    """Tasks for the UI and the AI."""
    out = []
    for r in c.execute("SELECT * FROM tasks ORDER BY rowid").fetchall():
        t = _task(r)
        always = t["schedule"] == ALWAYS
        t["when"] = "Always running" if always else cron.describe(t["schedule"])
        t["next"] = cron.next_run(t["schedule"], t["tz"], time.time()) if t["on"] and not always else None
        if t["kind"] == "script":
            t["publishes"] = scripts.names(t["id"])
            t["status"] = scripts.status(t["id"]) if always else None
        t["permissions"] = permissions(t["kind"], t["spec"])
        out.append(t)
    return out


def check(title, kind, spec, schedule, tz) -> tuple:
    """The same values, tidied up. Raises StoreError if they don't make a task."""
    title = str(title or "").strip()[:80]
    if not title:
        raise StoreError("the task needs a title")
    if kind not in KINDS:
        raise StoreError(f"kind must be one of {', '.join(KINDS)}")
    if not isinstance(spec, dict):
        raise StoreError("spec must be an object")
    spec = {"cleanup": _cleanup_spec, "request": _request_spec, "script": _script_spec}[kind](spec)
    schedule = " ".join(str(schedule or "").lower().split())
    cron.zone(tz)
    if schedule == ALWAYS:
        if kind != "script":
            raise StoreError("only a script can run always; this needs a schedule")
    elif cron.next_run(schedule, tz, time.time()) is None:
        raise StoreError("this schedule never runs")
    return title, kind, spec, schedule, tz


def save(c, tid: str | None, title, kind, spec, schedule, tz, origin: dict | None = None) -> dict:
    """Create or change a task. It has to be turned on (again) if anything but the title changed.

    `origin`: set when it is installed or updated from GitHub. An installed task whose spec is
    changed by hand is no longer that plugin: an update would silently undo the change."""
    title, kind, spec, schedule, tz = check(title, kind, spec, schedule, tz)
    if tid and not origin:
        old = get(c, tid)
        origin = old["origin"] if (old["kind"], old["spec"]) == (kind, spec) else None
    values = (title, kind, json.dumps(spec), schedule, tz, json.dumps(origin) if origin else None)
    if tid:
        get(c, tid)
        c.execute("UPDATE tasks SET title=?, kind=?, spec=?, schedule=?, tz=?, origin=? WHERE id=?", (*values, tid))
        if not get(c, tid)["on"]:
            c.execute("UPDATE tasks SET approved=NULL WHERE id=?", (tid,))  # changing it back doesn't turn it on
    else:
        if c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] >= MAX_TASKS:
            raise StoreError(f"there can be at most {MAX_TASKS} tasks")
        tid = "t" + uuid.uuid4().hex[:8]
        c.execute("INSERT INTO tasks (title, kind, spec, schedule, tz, origin, id) VALUES (?,?,?,?,?,?,?)", (*values, tid))
    c.commit()
    return get(c, tid)


def switch(c, tid: str, on: bool, version: str | None = None):
    """Turn on exactly the version the owner has seen, or turn off."""
    t = get(c, tid)
    if on and version != t["version"]:
        raise StoreError("this task was changed in the meantime; look at it again")
    c.execute("UPDATE tasks SET approved=? WHERE id=?", (t["version"] if on else None, tid))
    c.commit()


def delete(c, tid: str):
    get(c, tid)
    c.execute("DELETE FROM tasks WHERE id=?", (tid,))
    c.commit()


# ---------- running ----------

def runs(c, limit: int = 30) -> list[dict]:
    """Newest first. `ok` is None while running."""
    return [{**dict(r), "ok": None if r["ok"] is None else bool(r["ok"]), "detail": json.loads(r["detail"])}
            for r in c.execute("SELECT * FROM task_runs ORDER BY id DESC LIMIT ?", (limit,))]


def size_text(n: float) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1000:
            return f"{n:.0f} {unit}"
        n /= 1000
    return f"{n:.1f} GB"


def _clean(before: dict, ids: list[str]) -> tuple[bool, str, dict]:
    result = asyncio.run(helper_client.cleanup_run(before, ids))
    done, failed = result["done"], result["failed"]
    summary = f"Freed about {size_text(result['size'])}" if done else "Nothing was deleted"
    if failed:
        summary += f"; {len(failed)} {'step' if len(failed) == 1 else 'steps'} failed: {failed[0]['detail']}"
    return not failed, summary[:300], {"done": done[:MAX_LISTED], "count": len(done), "failed": failed[:20]}


def _do(task: dict) -> tuple[bool, str, dict]:
    if task["kind"] == "cleanup":
        found = asyncio.run(helper_client.cleanup_preview(task["spec"]["days"]))
        if not found["items"]:
            return True, "Nothing to clean up", {}
        return _clean(found["before"], [i["id"] for i in found["items"]])
    if task["kind"] == "script":
        return scripts.run_once(task)
    grants = permissions("request", task["spec"])
    with closing(store.db()) as c:
        values = {r["name"]: r["value"] for r in c.execute("SELECT name, value FROM secrets") if r["name"] in grants["secrets"]}
    r = asyncio.run(proxy_request(task["spec"], grants, values))
    return r["status"] < 400, f"{_host(task['spec']['url'])} answered {r['status']}", {}


def _record(run_id: int, title: str, work):
    try:
        try:
            ok, summary, detail = work()
        except (ProxyError, helper_client.HelperError, scripts.ScriptError) as e:
            ok, summary, detail = False, (getattr(e, "detail", None) or str(e))[:300], {}
        except Exception as e:  # network trouble. The message could contain a URL with a secret in it
            ok, summary, detail = False, f"Failed: {type(e).__name__}", {}
        with closing(store.db()) as c:
            c.execute("UPDATE task_runs SET finished=?, ok=?, summary=?, detail=? WHERE id=?",
                      (time.time(), int(ok), summary, json.dumps(detail), run_id))
            c.execute("DELETE FROM task_runs WHERE id <= ?", (run_id - MAX_RUNS,))
            c.commit()
        print(f"task {title!r}: {summary}", flush=True)
    finally:
        _running.release()


def _start(title: str, task_id: str | None, work) -> threading.Thread:
    """Runs in the background; the caller holds _running, which is released at the end."""
    try:
        with closing(store.db()) as c:
            run_id = c.execute("INSERT INTO task_runs (task_id, title, started) VALUES (?,?,?)",
                               (task_id, title, time.time())).lastrowid
            c.commit()
        thread = threading.Thread(target=_record, args=(run_id, title, work), daemon=True)
        thread.start()
        return thread
    except BaseException:
        _running.release()
        raise


def _claim():
    if not _running.acquire(blocking=False):
        raise StoreError("another task is still running; try again when it is done")


def run_cleanup(before: dict, ids: list[str]) -> threading.Thread:
    """The owner looked at a preview and pressed Delete."""
    _claim()
    return _start("Cleanup by hand", None, lambda: _clean(before, ids))


def run_now(task: dict) -> threading.Thread:
    """Run now. Cleanups go through a preview instead."""
    if task["kind"] == "cleanup":
        raise StoreError("a cleanup needs a preview first")
    if task["schedule"] == ALWAYS:
        raise StoreError("this script is always running")
    if not task["on"]:
        raise StoreError("turn the task on first")
    _claim()
    return _start(task["title"], task["id"], lambda: _do(task))


# ---------- the clock ----------

def queue_due(minute: int):
    """Line up what is due in this minute (minutes since 1970). A task that is still waiting or
    running isn't lined up a second time."""
    with closing(store.db()) as c:
        tasks = [_task(r) for r in c.execute("SELECT * FROM tasks WHERE approved IS NOT NULL ORDER BY rowid").fetchall()]
    for t in tasks:
        try:
            if t["on"] and t["schedule"] != ALWAYS and t["id"] not in _waiting and cron.due(t["schedule"], t["tz"], minute * 60):
                _waiting.add(t["id"])
                _queue.put(t["id"])
        except StoreError as e:  # e.g. a time zone this system no longer knows
            print(f"task {t['title']!r} was skipped: {e}", flush=True)


def run_next():
    """Run the next waiting task, as it is by then: it may have been changed or turned off."""
    tid = _queue.get()
    try:
        with closing(store.db()) as c:
            row = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        task = row and _task(row)
        if task and task["on"]:
            _running.acquire()
            _start(task["title"], tid, lambda: _do(task)).join()
    finally:
        _waiting.discard(tid)


def _forever(step):
    while True:
        try:
            step()
        except Exception as e:
            print(f"scheduler: {type(e).__name__}: {e}", flush=True)
            time.sleep(1)


def _tick(done: list[int]):
    time.sleep(60 - time.time() % 60 + 0.05)
    last, now = done[0], int(time.time() // 60)
    done[0] = now
    # Catch up on a short delay, but not on hours of sleep or a clock that was just set.
    for minute in range(last + 1 if 0 < now - last <= MAX_LATE else now, now + 1):
        queue_due(minute)
    scripts.flush()


def sync():
    """After tasks changed or the runner connected: run the scripts that should always run."""
    with closing(store.db()) as c:
        tasks = [_task(r) for r in c.execute("SELECT * FROM tasks ORDER BY rowid").fetchall()]
    scripts.reconcile([t for t in tasks if t["on"] and t["schedule"] == ALWAYS],
                      {t["version"] for t in tasks if t["on"]}, {t["id"] for t in tasks})


scripts.on_connect = sync


def start_clock():
    with closing(store.db()) as c:
        c.execute("UPDATE task_runs SET finished=?, ok=0, summary='LabCanvas was stopped during this run' WHERE ok IS NULL",
                  (time.time(),))
        c.commit()
    scripts.listen()
    sync()
    done = [int(time.time() // 60)]
    for step in (lambda: _tick(done), run_next):
        threading.Thread(target=_forever, args=(step,), daemon=True).start()
