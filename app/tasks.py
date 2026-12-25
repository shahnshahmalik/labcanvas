"""Scheduled tasks: LabCanvas's own crons.

There are two kinds, and neither can run a command:
  cleanup  asks the helper to delete old build cache, images and logs (rules: app/cleanup.py)
  request  calls a URL, e.g. a webhook or a health check

A task only runs after the owner turned it on, and that covers exactly the version they saw: any
change to what it does or when turns it off again. The AI can write tasks, but not turn them on, and
it can't start a cleanup.
"""

import asyncio
import hashlib
import json
import queue
import threading
import time
import uuid
from contextlib import closing
from urllib.parse import urlsplit

from . import cleanup, cron, helper_client, store
from .proxy import METHODS, SECRET_RE, ProxyError, proxy_request
from .store import StoreError

KINDS = ("cleanup", "request")
MAX_TASKS = 50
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


def _host(url: str) -> str:
    parts = urlsplit(url)
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"{host}:{parts.port}" if parts.port else host


def permissions(kind: str, spec: dict) -> dict:
    """What a request may use: the host of its URL and the secrets it names. Shown before turning it on."""
    if kind != "request":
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
        t["when"] = cron.describe(t["schedule"])
        t["next"] = cron.next_run(t["schedule"], t["tz"], time.time()) if t["on"] else None
        t["permissions"] = permissions(t["kind"], t["spec"])
        out.append(t)
    return out


def save(c, tid: str | None, title, kind, spec, schedule, tz) -> dict:
    """Create or change a task. It has to be turned on (again) if anything but the title changed."""
    title = str(title or "").strip()[:80]
    if not title:
        raise StoreError("the task needs a title")
    if kind not in KINDS:
        raise StoreError(f"kind must be one of {', '.join(KINDS)}")
    if not isinstance(spec, dict):
        raise StoreError("spec must be an object")
    spec = _cleanup_spec(spec) if kind == "cleanup" else _request_spec(spec)
    schedule = " ".join(str(schedule or "").lower().split())
    cron.zone(tz)
    if cron.next_run(schedule, tz, time.time()) is None:
        raise StoreError("this schedule never runs")
    values = (title, kind, json.dumps(spec), schedule, tz)
    if tid:
        get(c, tid)
        c.execute("UPDATE tasks SET title=?, kind=?, spec=?, schedule=?, tz=? WHERE id=?", (*values, tid))
        if not get(c, tid)["on"]:
            c.execute("UPDATE tasks SET approved=NULL WHERE id=?", (tid,))  # changing it back doesn't turn it on
    else:
        if c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] >= MAX_TASKS:
            raise StoreError(f"there can be at most {MAX_TASKS} tasks")
        tid = "t" + uuid.uuid4().hex[:8]
        c.execute("INSERT INTO tasks (title, kind, spec, schedule, tz, id) VALUES (?,?,?,?,?,?)", (*values, tid))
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
    grants = permissions("request", task["spec"])
    with closing(store.db()) as c:
        values = {r["name"]: r["value"] for r in c.execute("SELECT name, value FROM secrets") if r["name"] in grants["secrets"]}
    r = asyncio.run(proxy_request(task["spec"], grants, values))
    return r["status"] < 400, f"{_host(task['spec']['url'])} answered {r['status']}", {}


def _record(run_id: int, title: str, work):
    try:
        try:
            ok, summary, detail = work()
        except (ProxyError, helper_client.HelperError) as e:
            ok, summary, detail = False, e.detail[:300], {}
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


def run_request(task: dict) -> threading.Thread:
    """Run now. Cleanups go through a preview instead."""
    if task["kind"] != "request":
        raise StoreError("a cleanup needs a preview first")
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
            if t["on"] and t["id"] not in _waiting and cron.due(t["schedule"], t["tz"], minute * 60):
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


def start_clock():
    with closing(store.db()) as c:
        c.execute("UPDATE task_runs SET finished=?, ok=0, summary='LabCanvas was stopped during this run' WHERE ok IS NULL",
                  (time.time(),))
        c.commit()
    done = [int(time.time() // 60)]
    for step in (lambda: _tick(done), run_next):
        threading.Thread(target=_forever, args=(step,), daemon=True).start()
