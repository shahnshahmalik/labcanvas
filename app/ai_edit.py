"""AI chat for the widget editor.

The conversation is stored per widget (edit_messages), so it can be continued after a reload or
from another device. The page sends the current draft (manifest + code) with every message. Tools
edit that draft in memory and each change is streamed back as a "draft" event; the widget itself
isn't changed until the user presses Save.
"""

import asyncio
import json
from contextlib import closing
from pathlib import Path

from . import ai, store
from .store import StoreError

EDIT_PROMPT = (Path(__file__).parent / "prompt_edit.md").read_text() + "\n\n" + ai.WIDGET_GUIDE
MAX_ROUNDS = 12
MAX_HISTORY = 30  # prior user/assistant messages sent to the model (text only)
MAX_STORED = 200  # messages kept per widget, including tool and error lines
_lock = asyncio.Lock()

EDIT_TOOLS = [
    {
        "name": "edit_code",
        "description": "Apply exact find/replace edits to the widget's index.html, in order. Each `find` must "
                       "occur exactly once in the current code (include enough surrounding text to be unique).",
        "input_schema": {
            "type": "object",
            "properties": {"edits": {"type": "array", "items": {
                "type": "object",
                "properties": {"find": {"type": "string"}, "replace": {"type": "string"}},
                "required": ["find", "replace"]}}},
            "required": ["edits"],
        },
    },
    {
        "name": "write_code",
        "description": "Replace the widget's whole index.html. Use for rewrites; prefer edit_code for small changes.",
        "input_schema": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]},
    },
    {
        "name": "update_manifest",
        "description": "Change manifest fields. Given fields replace the current value; omitted ones are kept. "
                       "`props` replaces the whole settings schema, so include existing props you want to keep.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"}, "description": {"type": "string"},
                "size": {"type": "object", "properties": {"w": {"type": "integer"}, "h": {"type": "integer"}}},
                "hosts": {"type": "array", "items": {"type": "string"}},
                "secrets": {"type": "array", "items": {"type": "string"}},
                "capabilities": {"type": "array", "items": {"type": "string", "enum": sorted(store.CAPABILITIES)}},
                "props": {"type": "object"},
            },
        },
    },
]


def apply_tool(name: str, args, draft: dict) -> tuple[str, str]:
    """Mutates draft {"manifest", "code"}. Returns (result for the model, short summary for the UI)."""
    if not isinstance(args, dict):
        raise StoreError("tool input must be an object")
    if name == "edit_code":
        edits = args.get("edits")
        if not isinstance(edits, list) or not edits:
            raise StoreError("edits must be a non-empty array")
        code = draft["code"]
        for i, e in enumerate(edits):
            if not isinstance(e, dict) or not isinstance(e.get("find"), str) or not isinstance(e.get("replace"), str):
                raise StoreError(f"edit {i + 1}: find and replace must be strings")
            n = code.count(e["find"]) if e["find"] else 0
            if n != 1:
                raise StoreError(f"edit {i + 1}: `find` matched {n} times; it must match exactly once. "
                                 "Copy the text exactly from <current_widget> and include more context.")
            code = code.replace(e["find"], e["replace"], 1)
        if len(code.encode()) > store.MAX_CODE:
            raise StoreError("code would exceed 200 KB")
        draft["code"] = code
        return json.dumps({"applied": len(edits), "code_bytes": len(code.encode())}), \
            f"Edited code ({len(edits)} change{'s' if len(edits) != 1 else ''})"
    if name == "write_code":
        code = args.get("code")
        if not isinstance(code, str) or not code.strip():
            raise StoreError("code must be a non-empty string")
        if len(code.encode()) > store.MAX_CODE:
            raise StoreError("code exceeds 200 KB")
        draft["code"] = code
        return json.dumps({"written": len(code.encode())}), "Rewrote the code"
    if name == "update_manifest":
        m = json.loads(json.dumps(draft["manifest"]))
        perms = m.setdefault("permissions", {})
        for k in ("name", "description", "size", "props"):
            if k in args:
                m[k] = args[k]
        for k in ("hosts", "secrets", "capabilities"):
            if k in args:
                perms[k] = args[k]
        validated = store.validate_manifest(m, draft.get("type_id") or "draft")  # raises on bad input
        validated.pop("id", None)
        draft["manifest"] = validated
        return json.dumps({"manifest": validated}), "Updated the manifest"
    raise StoreError(f"unknown tool {name}")


def _user_turn(message: str, draft: dict, errors: list[str]) -> str:
    widget = json.dumps({"manifest": draft["manifest"]}, indent=1)
    parts = [message, "", "<current_widget>", widget, "index.html:", draft["code"], "</current_widget>"]
    if errors:
        parts += ["<preview_errors>", *[e[:300] for e in errors[:10]], "</preview_errors>"]
    return "\n".join(parts)


def load_history(c, wid: str) -> list[dict]:
    """What the editor shows: {"role": user|assistant|tool|error, ...}, oldest first."""
    return [json.loads(r["data"]) for r in c.execute("SELECT data FROM edit_messages WHERE wid=? ORDER BY id", (wid,))]


def clear_history(c, wid: str):
    c.execute("DELETE FROM edit_messages WHERE wid=?", (wid,))
    c.commit()


def _append(wid: str, msg: dict):
    with closing(store.db()) as c:
        # The widget may have been removed while the model was answering.
        c.execute("INSERT INTO edit_messages (wid, data) SELECT ?, ? WHERE EXISTS (SELECT 1 FROM widgets WHERE id=?)",
                  (wid, json.dumps(msg), wid))
        c.execute("DELETE FROM edit_messages WHERE wid=? AND id NOT IN "
                  "(SELECT id FROM edit_messages WHERE wid=? ORDER BY id DESC LIMIT ?)", (wid, wid, MAX_STORED))
        c.commit()


def _model_rows(history: list[dict]) -> list[dict]:
    rows = []
    for h in [h for h in history if h["role"] in ("user", "assistant") and h.get("text")][-MAX_HISTORY:]:
        text = h["text"][:8000]
        if h["role"] == "user":
            rows.append({"role": "user", "text": text})
        elif rows:  # the conversation sent to the model must start with a user message
            rows.append({"role": "assistant", "text": text, "tool_calls": []})
    return rows


async def edit_chat(wid: str, draft: dict, message: str, errors: list[str]):
    """Async generator of events: text, tool_start, tool, draft, error, done."""
    if _lock.locked():
        yield {"type": "error", "message": "The editor assistant is busy with another request."}
        return
    async with _lock:
        with closing(store.db()) as c:
            store.get_widget_row(c, wid)
            cfg = ai.get_config(c)
            key = store.get_setting(c, f"ai_key:{cfg['provider']}")
            history = load_history(c, wid)
        if cfg["provider"] != "ollama" and not key:
            yield {"type": "error", "message": "Add an API key in the assistant's settings on the dashboard first."}
            return

        rows = _model_rows(history) + [{"role": "user", "text": _user_turn(message, draft, errors)}]
        _append(wid, {"role": "user", "text": message})
        text = ""  # assistant text streamed but not stored yet
        try:
            async for ev in _run(cfg, key, rows, draft):
                if ev["type"] == "text":
                    text += ev["text"]
                elif ev["type"] == "retry":
                    text = ""
                elif ev["type"] in ("tool_start", "tool", "error"):
                    if text.strip():
                        _append(wid, {"role": "assistant", "text": text})
                    text = ""
                    if ev["type"] == "tool":
                        _append(wid, {"role": "tool", "ok": ev["ok"], "summary": ev["summary"]})
                    elif ev["type"] == "error":
                        _append(wid, {"role": "error", "text": ev["message"]})
                yield ev
        finally:  # also when the user presses Stop or closes the page
            if text.strip():
                _append(wid, {"role": "assistant", "text": text})


async def _run(cfg: dict, key: str | None, rows: list[dict], draft: dict):
    turn = ai._anthropic_turn if cfg["provider"] == "anthropic" else ai._openai_turn
    for _ in range(MAX_ROUNDS):
        final = None
        try:
            async for ev in turn(cfg, key, rows, system=EDIT_PROMPT, tool_defs=EDIT_TOOLS):
                if ev["type"] == "_final":
                    final = ev
                else:
                    yield ev
        except ai.AIError as e:
            yield {"type": "error", "message": str(e)}
            break
        row = final["row"]
        rows.append(row)
        if final["stop"] == "refusal":
            yield {"type": "error", "message": "The model declined this request."}
            break
        if final["stop"] == "truncated":
            yield {"type": "error", "message": "The response was cut off before the edit was complete. Try a smaller change."}
            break
        if not row["tool_calls"]:
            break
        results, changed = [], False
        for call in row["tool_calls"]:
            try:
                if isinstance(call["args"], dict) and "__invalid_json__" in call["args"]:
                    raise StoreError("tool arguments were not valid JSON")
                content, summary = apply_tool(call["name"], call["args"], draft)
                changed = True
                res = {"id": call["id"], "name": call["name"], "content": content}
                yield {"type": "tool", "name": call["name"], "ok": True, "summary": summary}
            except StoreError as e:
                res = {"id": call["id"], "name": call["name"], "content": f"Error: {e}", "is_error": True}
                yield {"type": "tool", "name": call["name"], "ok": False, "summary": str(e)}
            results.append(res)
        rows.append({"role": "tool", "results": results})
        if changed:
            yield {"type": "draft", "manifest": draft["manifest"], "code": draft["code"]}
    else:
        yield {"type": "error", "message": f"Stopped after {MAX_ROUNDS} steps."}
    yield {"type": "done"}
