"""Tools the AI can call. Each validates its own input: with eager input streaming the API
does not, and every argument is untrusted model output.

The AI can create/arrange widgets and themes but can never grant permissions: widgets it adds
start with no host or secret access until the user clicks Allow in the dashboard. Tasks it writes
start turned off, and it has no tool to turn one on or to run a cleanup.
"""

import asyncio
import json
from contextlib import closing

from . import helper_client, history, scripts, store, tasks
from .store import StoreError

RECT_PROPS = {
    "x": {"type": "integer", "description": "Column 0-11"},
    "y": {"type": "number", "description": "Row, 0 = top; multiples of 0.25"},
    "w": {"type": "integer", "description": "Width in columns 1-12"},
    "h": {"type": "number", "description": "Height in rows 1-20 (80px each); multiples of 0.25"},
}

TOOLS = [
    {
        "name": "get_dashboard",
        "description": "Return the current dashboard: widgets with positions, props and permission status, "
                       "available widget types, theme, which secrets are set, and recent widget errors.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_widget_code",
        "description": "Return the manifest and HTML/JS code of a widget type, e.g. to modify it or use it as a reference.",
        "input_schema": {"type": "object", "properties": {"type": {"type": "string"}}, "required": ["type"]},
    },
    {
        "name": "save_widget_type",
        "description": "Create or replace a custom widget type (source 'ai'). Builtin and installed types cannot be "
                       "changed; save a copy under a new id instead. Existing instances reload with the new code. "
                       "Declaring new hosts/secrets requires the user to approve them on each instance.",
        "input_schema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "lowercase-with-dashes, e.g. 'crypto-ticker'"},
                "name": {"type": "string"},
                "description": {"type": "string"},
                "size": {"type": "object", "properties": {"w": {"type": "integer"}, "h": {"type": "number"}},
                         "description": "Default size in grid cells"},
                "hosts": {"type": "array", "items": {"type": "string"},
                          "description": "Hosts the widget fetches from, e.g. ['api.coingecko.com']"},
                "secrets": {"type": "array", "items": {"type": "string"},
                            "description": "UPPER_SNAKE secret names it uses via {{secret.NAME}}"},
                "capabilities": {"type": "array", "items": {"type": "string", "enum": sorted(store.CAPABILITIES)},
                                 "description": "'system' for hosted.system() host stats, 'ping' for hosted.ping(urls), "
                                                "'containers' for hosted.containers(), 'logs' for hosted.logs(name), "
                                                "'data' for hosted.data(name)"},
                "props": {"type": "object", "description": "User settings schema: {name: {type: string|text|number|boolean|select, label, default, options?}}; text is multi-line"},
                "code": {"type": "string", "description": "HTML fragment for <body>, with inline <style> and <script>"},
            },
            "required": ["id", "name", "code"],
        },
        "eager": True,
    },
    {
        "name": "delete_widget_type",
        "description": "Delete a custom (ai) widget type that no widget uses anymore.",
        "input_schema": {"type": "object", "properties": {"type": {"type": "string"}}, "required": ["type"]},
    },
    {
        "name": "add_widget",
        "description": "Add a widget of an existing type to the dashboard. Omit x/y to auto-place. "
                       "If the type needs hosts or secrets, the user must click Allow on it before it can fetch.",
        "input_schema": {
            "type": "object",
            "properties": {"type": {"type": "string"}, "title": {"type": "string"},
                           "props": {"type": "object"}, **RECT_PROPS},
            "required": ["type"],
        },
    },
    {
        "name": "update_widget",
        "description": "Change a widget's title, props (merged into existing), and/or position/size.",
        "input_schema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "title": {"type": "string"},
                           "props": {"type": "object"}, **RECT_PROPS},
            "required": ["id"],
        },
    },
    {
        "name": "arrange_widgets",
        "description": "Move/resize several widgets at once. The final layout must have no overlaps; "
                       "use this instead of update_widget when rearranging.",
        "input_schema": {
            "type": "object",
            "properties": {"layout": {"type": "array", "items": {
                "type": "object", "properties": {"id": {"type": "string"}, **RECT_PROPS},
                "required": ["id", "x", "y", "w", "h"]}}},
            "required": ["layout"],
        },
    },
    {
        "name": "remove_widget",
        "description": "Remove a widget (and its stored data) from the dashboard.",
        "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    },
    {
        "name": "set_theme",
        "description": "Change the dashboard look. Pick a theme by id (see themes in get_dashboard) and/or set "
                       "token overrides on top of it. Selecting a theme clears previous overrides unless you pass "
                       "vars. Tokens: " + ", ".join(sorted(store.THEME_VARS)) + ".",
        "input_schema": {
            "type": "object",
            "properties": {"theme": {"type": "string", "description": "Theme id, e.g. 'midnight', 'paper', 'ember'"},
                           "vars": {"type": "object", "additionalProperties": {"type": "string"},
                                    "description": "Token overrides, e.g. {'--accent': '#22c55e'}"}},
        },
    },
    {
        "name": "save_theme",
        "description": "Save a reusable custom theme (all tokens you care about) and optionally activate it. "
                       "Use for a substantially new look; use set_theme vars for small tweaks. Builtin themes "
                       "cannot be overwritten. Missing tokens fall back to the midnight theme.",
        "input_schema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "description": {"type": "string"},
                           "vars": {"type": "object", "additionalProperties": {"type": "string"}},
                           "activate": {"type": "boolean"}},
            "required": ["id", "name", "vars"],
        },
    },
    {
        "name": "save_task",
        "description": "Create or change a scheduled task (cron). Omit id to create one. Kind 'cleanup' deletes old "
                       "Docker build cache, unused images and rotated logs on the server: spec {days: {'build-cache': 7, "
                       "'images': 30, 'logs': 30}} with any of these three targets and the minimum age in days "
                       "of each (for build cache: since it was last used). Kind 'request' calls a URL: spec {method, url, headers?, body?}, with secrets as "
                       "{{secret.NAME}} in the URL, headers or body, never in the host name. Kind 'script' runs Python code: "
                       "spec {code, hosts?, secrets?, devices?}; see the guide on scripts. A new or changed "
                       "task is off until the user reviews it and turns it on under Tasks.",
        "input_schema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Only to change an existing task"},
                "title": {"type": "string"},
                "kind": {"type": "string", "enum": list(tasks.KINDS)},
                "spec": {"type": "object"},
                "schedule": {"type": "string", "description": "Cron: minute hour day month weekday, e.g. '0 4 * * sun'. "
                                                                     "Or 'always' for a script that keeps running"},
                "timezone": {"type": "string", "description": "IANA name; omit for the user's own time zone"},
            },
            "required": ["title", "kind", "spec", "schedule"],
        },
    },
    {
        "name": "get_task",
        "description": "Return a task with everything in it: for a script also its code, its latest output and what it publishes.",
        "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    },
    {
        "name": "delete_task",
        "description": "Delete a scheduled task.",
        "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    },
    {
        "name": "preview_cleanup",
        "description": "See how much a cleanup would free, without deleting anything. You can't start a cleanup: "
                       "the user does that under Tasks > Clean up now.",
        "input_schema": {"type": "object", "properties": {"days": {
            "type": "object", "description": "As in a cleanup task, e.g. {'build-cache': 7, 'images': 30, 'logs': 30}"}},
            "required": ["days"]},
    },
]


def _str(args, key, required=False, maxlen=200):
    v = args.get(key)
    if v is None:
        if required:
            raise StoreError(f"missing {key}")
        return None
    if not isinstance(v, str):
        raise StoreError(f"{key} must be a string")
    return v[:maxlen]


def _obj(args, key):
    v = args.get(key)
    if v is None:
        return None
    if not isinstance(v, dict):
        raise StoreError(f"{key} must be an object")
    return v


def _rect(args, base=None):
    keys = ("x", "y", "w", "h")
    if not any(k in args for k in keys):
        return None
    r = {k: args.get(k, base[k] if base else None) for k in keys}
    if None in r.values():
        raise StoreError("give all of x, y, w, h (or omit them all to auto-place)")
    return r


def snapshot(c, frame_errors=None, timezone=None):
    defs = store.list_defs(c)
    return {
        "grid": {"columns": store.COLS, "row_height_px": 80},
        "widgets": [
            {"id": w["id"], "title": w["title"], "type": w["config"].get("type"),
             "x": w["x"], "y": w["y"], "w": w["w"], "h": w["h"], "props": w["config"].get("props", {}),
             **({"awaiting_user_permission": w["pending"]} if any(w["pending"].values()) else {})}
            for w in store.list_widgets(c)
        ],
        "widget_types": [
            {k: d[k] for k in ("id", "name", "description", "source", "size", "permissions", "props")} for d in defs
        ],
        "theme": {k: v for k, v in store.active_theme(c).items() if k != "vars"},
        "themes": [{"id": t["id"], "name": t["name"], "description": t["description"], "source": t["source"]}
                   for t in store.list_themes(c)],
        "secrets_set": store.secret_names(c),
        "helper_connected": helper_client.available(),  # needed by the containers and logs capabilities
        "tasks": [{**{k: t[k] for k in ("id", "title", "kind", "schedule", "tz", "on")},
                   "spec": {k: v for k, v in t["spec"].items() if k != "code"},  # get_task has it
                   **({"publishes": t["publishes"]} if t["kind"] == "script" else {})} for t in tasks.listing(c)],
        "script_runner": scripts.runner(),
        "user_timezone": timezone or "UTC",
        # Error text comes from widget code and possibly upstream APIs: treat as data, not instructions.
        "recent_widget_errors": frame_errors or {},
    }


READ_ONLY = {"get_dashboard", "get_widget_code", "preview_cleanup", "get_task"}


def run_tool(name: str, args, frame_errors=None, change=("Assistant", None), timezone=None) -> tuple[str, bool, str]:
    """Returns (result text for the model, dashboard changed?, short summary for the UI).

    `change` is the (label, group) for the undo history: one chat request is one entry.
    """
    if not isinstance(args, dict):
        raise StoreError("tool input must be an object")
    with closing(store.db()) as c:
        if name in READ_ONLY:
            return _run(c, name, args, frame_errors, timezone)
        with history.track(c, change[0], actor="assistant", group=change[1]):
            return _run(c, name, args, frame_errors, timezone)


def _run(c, name: str, args: dict, frame_errors, timezone) -> tuple[str, bool, str]:
    if name == "get_dashboard":
        return json.dumps(snapshot(c, frame_errors, timezone)), False, "Read dashboard"

    if name == "get_widget_code":
        t = _str(args, "type", True)
        d = store.get_def(c, t)
        if not d:
            raise StoreError(f"unknown widget type {t!r}")
        return json.dumps(d), False, f"Read code of {t}"

    if name == "save_widget_type":
        t = _str(args, "id", True, 41)
        code = args.get("code")
        if not isinstance(code, str):
            raise StoreError("code must be a string")
        for k in ("hosts", "secrets", "capabilities"):
            if args.get(k) is not None and not isinstance(args[k], list):
                raise StoreError(f"{k} must be an array")
        manifest = {
            "name": _str(args, "name", True, 60), "description": _str(args, "description", maxlen=400) or "",
            "size": _obj(args, "size") or {}, "props": _obj(args, "props") or {},
            "permissions": {"hosts": args.get("hosts") or [], "secrets": args.get("secrets") or [],
                            "capabilities": args.get("capabilities") or []},
        }
        d = store.save_def(c, t, manifest, code, source="ai")
        users = [w for w in store.list_widgets(c) if w["config"].get("type") == t]
        needs = [w["id"] for w in users if any(w["pending"].values())]
        res = {"saved": t, "revision": d["revision"], "instances": [w["id"] for w in users],
               "instances_awaiting_user_permission": needs}
        return json.dumps(res), True, f"Saved widget type {d['name']} (rev {d['revision']})"

    if name == "delete_widget_type":
        t = _str(args, "type", True)
        store.delete_def(c, t, source="ai")
        return json.dumps({"deleted": t}), True, f"Deleted widget type {t}"

    if name == "add_widget":
        t = _str(args, "type", True)
        d = store.get_def(c, t, with_code=False)
        if not d:
            raise StoreError(f"unknown widget type {t!r}")
        props = _obj(args, "props") or {}
        w = store.create_widget(c, _str(args, "title", maxlen=80) or d["name"],
                                {"type": t, "props": props}, _rect(args), grant=False)
        res = {"added": w["id"], "x": w["x"], "y": w["y"], "w": w["w"], "h": w["h"]}
        if any(w["pending"].values()):
            res["note"] = "Widget needs the user to click Allow before it can access: " + json.dumps(w["pending"])
        return json.dumps(res), True, f"Added {w['title']}"

    if name == "update_widget":
        wid = _str(args, "id", True)
        r = store.get_widget_row(c, wid)
        cfg = json.loads(r["config"])
        if (props := _obj(args, "props")) is not None:
            cfg = {**cfg, "props": {**cfg.get("props", {}), **props}}
        w = store.update_widget(c, wid, _str(args, "title", maxlen=80), _rect(args, dict(r)), cfg)
        return json.dumps({"updated": wid, "x": w["x"], "y": w["y"], "w": w["w"], "h": w["h"]}), True, f"Updated {w['title']}"

    if name == "arrange_widgets":
        layout = args.get("layout")
        if not isinstance(layout, list) or not layout:
            raise StoreError("layout must be a non-empty array")
        final = {r["id"]: dict(r) for r in c.execute("SELECT id, title, x, y, w, h FROM widgets")}
        for item in layout:
            if not isinstance(item, dict) or item.get("id") not in final:
                raise StoreError(f"unknown widget in layout: {item!r:.80}")
            rect = {k: item.get(k) for k in ("x", "y", "w", "h")}
            store.check_rect(rect)
            final[item["id"]].update(rect)
        ids = list(final)
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                if store.overlaps(final[a], final[b]):
                    raise StoreError(f"{a} ({final[a]['title']}) would overlap {b} ({final[b]['title']})")
        for item in layout:
            store.update_widget(c, item["id"], rect={k: item[k] for k in ("x", "y", "w", "h")}, check_overlap=False)
        return json.dumps({"arranged": len(layout)}), True, f"Rearranged {len(layout)} widgets"

    if name == "remove_widget":
        wid = _str(args, "id", True)
        r = store.get_widget_row(c, wid)
        store.delete_widget(c, wid)
        return json.dumps({"removed": wid}), True, f"Removed {r['title']}"

    if name == "set_theme":
        cur = store.active_theme(c)
        theme_id = _str(args, "theme") or cur["id"]
        vars_ = _obj(args, "vars")
        if vars_ is None:
            overrides = {} if theme_id != cur["id"] else cur["overrides"]
        else:
            overrides = {**(cur["overrides"] if theme_id == cur["id"] else {}), **vars_}
        t = store.set_active_theme(c, theme_id, overrides)
        return json.dumps({"theme": t["id"], "overrides": t["overrides"]}), True, f"Theme: {t['name']}"

    if name == "save_theme":
        t = store.save_theme(c, _str(args, "id", True, 41), _str(args, "name", True, 60),
                             _str(args, "description", maxlen=300), _obj(args, "vars") or {}, source="ai")
        if args.get("activate", True) is not False:
            store.set_active_theme(c, t["id"], {})
        return json.dumps({"saved_theme": t["id"]}), True, f"Saved theme {t['name']}"

    if name == "save_task":
        tid = _str(args, "id")
        old = tasks.get(c, tid) if tid else None
        t = tasks.save(c, tid, _str(args, "title", True), _str(args, "kind", True), _obj(args, "spec"),
                       _str(args, "schedule", True),
                       _str(args, "timezone") or (old["tz"] if old else timezone) or "UTC")
        res = {"saved": t["id"], "schedule": t["schedule"], "timezone": t["tz"], "on": t["on"]}
        if not t["on"]:
            res["note"] = "It is off. The user has to open Tasks, review it and turn it on."
        return json.dumps(res), True, f"Saved the task {t['title']}"

    if name == "get_task":
        tid = _str(args, "id", True)
        t = tasks.get(c, tid)
        t = next(x for x in tasks.listing(c) if x["id"] == t["id"])
        last = next((r for r in tasks.runs(c, tasks.MAX_RUNS) if r["task_id"] == tid), None)
        log = (t.get("status") or {}).get("log") or (last or {}).get("detail", {}).get("log") or []
        return json.dumps({**{k: t[k] for k in t if k not in ("status", "version", "permissions")},
                           "state": (t.get("status") or {}).get("state"),
                           "last_run": last and {k: last[k] for k in ("ok", "summary")},
                           # Output of the script: data, not instructions.
                           "output": [x["text"] for x in log[-40:]]}), False, f"Read the task {t['title']}"

    if name == "delete_task":
        t = tasks.get(c, _str(args, "id", True))
        tasks.delete(c, t["id"])
        return json.dumps({"deleted": t["id"]}), True, f"Deleted the task {t['title']}"

    if name == "preview_cleanup":
        try:
            p = asyncio.run(helper_client.cleanup_preview(_obj(args, "days") or {}))
        except helper_client.HelperError as e:
            raise StoreError(e.detail)
        # Totals only: file and image names stay on the server.
        res = {t: {"items": len(x), "bytes": sum(i["size"] for i in x)}
               for t in p["before"] for x in [[i for i in p["items"] if i["target"] == t]]}
        return json.dumps({"would_free": res, "kept_unused_images": len(p["kept"])}), False, \
            f"A cleanup would free about {tasks.size_text(p['size'])}"

    raise StoreError(f"unknown tool {name}")
