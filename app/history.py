"""Undo history for the dashboard: widgets, widget types, themes, layout and scheduled tasks.

`track()` compares those tables before and after a change and stores the old rows of whatever
changed, so every way of changing the dashboard is covered without its own undo code. Going back
to an entry re-applies the old rows from the newest entry down to that one, and is itself recorded,
so it can be undone too.

What a task did when it ran can't be undone. Secrets, AI keys, the password and what widgets store are never part of the history. The stored
data of a removed widget is kept as long as an entry could bring that widget back.

The AI has no tool for this: undoing is up to the user.
"""

import json
import threading
import time
from contextlib import contextmanager

from . import store, tasks
from .store import StoreError

MAX_ENTRIES = 200
MAX_BYTES = 20 * 1024 * 1024
LAYOUT_WINDOW = 120  # seconds in which consecutive drags count as one change
AUTO_WINDOW = 60

# table -> (primary key, rows that belong to the history)
TABLES = {
    "widgets": ("id", "1"),
    "widget_defs": ("id", "source != 'builtin'"),
    "themes": ("id", "source != 'builtin'"),
    "settings": ("key", "key = 'theme'"),
    "tasks": ("id", "1"),
}
_lock = threading.RLock()


def _snapshot(c) -> dict:
    return {(t, r[pk]): dict(r) for t, (pk, where) in TABLES.items()
            for r in c.execute(f"SELECT * FROM {t} WHERE {where}")}


@contextmanager
def track(c, label: str, actor: str = "you", group: str | None = None, window: float | None = None, auto: bool = False):
    """Record what the block changes as one entry.

    Changes with the same `group` directly after each other share an entry (one assistant request,
    or a series of drags within `window` seconds). `auto` marks follow-up changes made by the page
    itself, such as closing gaps after a widget was removed: they join the change that caused them.
    """
    with _lock:
        before = _snapshot(c)
        try:
            yield
        finally:  # a failing block may have committed part of its work
            after = _snapshot(c)
            changed = {k: before.get(k) for k in {**before, **after} if before.get(k) != after.get(k)}
            if changed:
                _record(c, changed, label, actor, group, window, auto)
                if any(table == "tasks" for table, _ in changed):
                    tasks.sync()


def _record(c, changed: dict, label, actor, group, window, auto):
    now = time.time()
    last = c.execute("SELECT * FROM history ORDER BY id DESC LIMIT 1").fetchone()
    joins = last and ((auto and now - last["updated"] < AUTO_WINDOW) or
                      (group and last["grp"] == group and (window is None or now - last["updated"] < window)))
    if joins:
        rows = _load(last["rows"])
        for k, old in changed.items():
            rows.setdefault(k, old)  # keep the oldest state
        c.execute("UPDATE history SET rows=?, updated=? WHERE id=?", (_dump(rows), now, last["id"]))
    else:
        c.execute("INSERT INTO history (created, updated, actor, label, grp, rows) VALUES (?,?,?,?,?,?)",
                  (now, now, actor, label[:200], group, _dump(changed)))
    _prune(c)
    c.commit()


def _dump(rows: dict) -> str:
    return json.dumps([[t, key, old] for (t, key), old in rows.items()])


def _load(text: str) -> dict:
    return {(t, key): old for t, key, old in json.loads(text)}


def _prune(c):
    total, cut = 0, None
    for n, r in enumerate(c.execute("SELECT id, length(rows) AS size FROM history ORDER BY id DESC").fetchall()):
        total += r["size"]
        if n and (n >= MAX_ENTRIES or total > MAX_BYTES):  # always keep the newest
            cut = r["id"]
            break
    if cut is not None:
        c.execute("DELETE FROM history WHERE id<=?", (cut,))
        _drop_orphans(c)


def _drop_orphans(c):
    """Delete stored data of widgets that are gone and can no longer be brought back."""
    keep = {r["id"] for r in c.execute("SELECT id FROM widgets")}
    for r in c.execute("SELECT rows FROM history"):
        keep |= {key for (t, key), old in _load(r["rows"]).items() if t == "widgets" and old}
    for table in ("widget_storage", "edit_messages"):
        for r in c.execute(f"SELECT DISTINCT wid FROM {table}").fetchall():
            if r["wid"] not in keep:
                c.execute(f"DELETE FROM {table} WHERE wid=?", (r["wid"],))


def entries(c) -> list[dict]:
    """Newest first."""
    return [dict(r) for r in c.execute("SELECT id, updated AS time, actor, label FROM history ORDER BY id DESC")]


def go_back(c, entry_id: int) -> dict:
    """Put the dashboard back to how it was just before this entry."""
    with _lock:
        target = c.execute("SELECT label FROM history WHERE id=?", (entry_id,)).fetchone()
        if not target:
            raise StoreError("history entry not found")
        rows: dict = {}
        newer = c.execute("SELECT rows FROM history WHERE id>=? ORDER BY id DESC", (entry_id,)).fetchall()
        for r in newer:
            rows.update(_load(r["rows"]))
        with track(c, f"Undid: {target['label']}" if len(newer) == 1 else f"Went back to before: {target['label']}"):
            for (table, key), old in rows.items():
                _write(c, table, key, old)
            c.commit()
    return {"undone": len(newer)}


def _write(c, table: str, key: str, old: dict | None):
    pk, _ = TABLES[table]
    now = c.execute(f"SELECT * FROM {table} WHERE {pk}=?", (key,)).fetchone()
    if old is None:
        c.execute(f"DELETE FROM {table} WHERE {pk}=?", (key,))
        return
    if now and dict(now) == old:
        return
    if table == "widget_defs":  # the revision only goes up: open pages reload a widget when it changes
        old = {**old, "version": max(old["version"], now["version"] if now else 0) + 1}
    c.execute(f"INSERT OR REPLACE INTO {table} ({','.join(old)}) VALUES ({','.join('?' * len(old))})", list(old.values()))


def clear(c):
    with _lock:
        c.execute("DELETE FROM history")
        _drop_orphans(c)
        c.commit()
