import asyncio
import hashlib
import html
import json
import mimetypes
import secrets as pysecrets
import time
from contextlib import asynccontextmanager, closing, nullcontext
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, ai, ai_edit, auth, helper_client, history, plugins, scripts, store, system, tasks
from .proxy import ProxyError, proxy_request
from .store import StoreError, db

STATIC = store.ROOT / "static"
STATIC_NAMES = {p.name for p in STATIC.iterdir()}  # served without a login
SDK_JS = (Path(__file__).parent / "sdk.js").read_text()
FONTS_CSS = (STATIC / "fonts" / "fonts.css").read_text()
STORAGE_MAX_VALUE = 64 * 1024
STORAGE_MAX_KEYS = 100

mimetypes.add_type("application/manifest+json", ".webmanifest")



@asynccontextmanager
async def lifespan(_):
    tasks.start_clock()
    yield
    scripts.flush()


app = FastAPI(title="LabCanvas", version=__version__, lifespan=lifespan)


@app.middleware("http")
async def static_headers(request: Request, call_next):
    """Caching for static files, and CORS for fonts.

    The page loads every script and stylesheet as "<path>?v=<ASSET_VERSION>", so those responses
    can be cached forever: an upgrade changes the version and browsers fetch the new files.
    Unversioned requests must revalidate, so a stale copy is never used without asking.
    """
    response = await call_next(request)
    path = request.url.path
    if path.startswith(("/api/", "/frame/", "/frame-preview/", "/edit/")) or path == "/":
        return response  # these set their own headers
    if path.startswith("/fonts/"):
        # Widget frames have an opaque origin and font loads are CORS requests.
        response.headers["Access-Control-Allow-Origin"] = "*"
    if request.query_params.get("v") == ASSET_VERSION:
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path.startswith("/fonts/") and path.endswith(".woff2"):
        response.headers["Cache-Control"] = "public, max-age=604800"
    else:
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.middleware("http")
async def require_login(request: Request, call_next):
    """Everything needs a session, except what auth.is_public() lists."""
    if auth.ENABLED:
        path = request.url.path
        if not auth.is_public(path, STATIC_NAMES) and not auth.valid_session(request.cookies.get(auth.COOKIE)):
            return JSONResponse({"detail": "sign in first"}, status_code=401, headers={"Cache-Control": "no-store"})
        if request.method not in auth.SAFE_METHODS and auth.CSRF_HEADER not in request.headers:
            return JSONResponse({"detail": "missing X-LabCanvas header"}, status_code=403)
    return await call_next(request)


@app.exception_handler(auth.AuthError)
async def auth_error(_, e: auth.AuthError):
    headers = {"Retry-After": str(e.retry_after)} if e.retry_after else None
    return JSONResponse({"detail": e.detail}, status_code=e.status, headers=headers)


@app.exception_handler(helper_client.HelperError)
async def helper_error(_, e: helper_client.HelperError):
    return JSONResponse({"detail": e.detail}, status_code=e.status)


@app.exception_handler(StoreError)
async def store_error(_, e: StoreError):
    status = 404 if "not found" in str(e) else 400
    return JSONResponse({"detail": str(e)}, status_code=status)


store.migrate()
store.seed_builtin_widgets()
store.seed_themes()
store.seed_default_dashboard()
auth.init()


# ---------- login ----------

class PasswordIn(BaseModel):
    password: str = Field(max_length=1000)


class PasswordChangeIn(BaseModel):
    current: str = Field(max_length=1000)
    new: str = Field(max_length=1000)


def signed_in(request: Request, tokens: tuple[str, str]) -> JSONResponse:
    res = JSONResponse({"ok": True})
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").startswith("https")
    for name, token, days in ((auth.COOKIE, tokens[0], auth.SESSION_DAYS), (auth.DEVICE_COOKIE, tokens[1], auth.DEVICE_DAYS)):
        res.set_cookie(name, token, max_age=days * 86400, httponly=True, samesite="lax", secure=https)
    return res


def client_of(request: Request) -> str:
    return request.client.host if request.client else "?"


@app.get("/api/auth/status")
def auth_status(request: Request):
    return auth.status(request.cookies.get(auth.COOKIE))


@app.post("/api/auth/setup")
def auth_setup(body: PasswordIn, request: Request):
    """First visit only: choose the password."""
    return signed_in(request, auth.setup(body.password))


@app.post("/api/auth/login")
def auth_login(body: PasswordIn, request: Request):
    return signed_in(request, auth.login(body.password, client_of(request), request.cookies.get(auth.DEVICE_COOKIE)))


@app.post("/api/auth/password")
def auth_password(body: PasswordChangeIn, request: Request):
    return signed_in(request, auth.change_password(body.current, body.new, client_of(request),
                                                   request.cookies.get(auth.COOKIE), request.cookies.get(auth.DEVICE_COOKIE)))


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    auth.logout(request.cookies.get(auth.COOKIE))
    res = JSONResponse({"ok": True})
    res.delete_cookie(auth.COOKIE)
    return res


# ---------- undo history ----------

@app.get("/api/history")
def list_history():
    with closing(db()) as c:
        return history.entries(c)


@app.post("/api/history/{entry_id}/undo")
def undo(entry_id: int):
    """Put the dashboard back to how it was before this entry. Not exposed to the AI."""
    with closing(db()) as c:
        return history.go_back(c, entry_id)


@app.delete("/api/history", status_code=204)
def clear_history():
    with closing(db()) as c:
        history.clear(c)


# ---------- scheduled tasks and cleanup ----------
# Turning a task on and running a cleanup are up to the user. Neither is exposed to the AI.

class TaskIn(BaseModel):
    title: str = Field(max_length=200)
    kind: str
    spec: dict
    schedule: str = Field(max_length=200)
    tz: str = Field(max_length=60)


class SwitchIn(BaseModel):
    on: bool
    version: str | None = None  # the version the user has seen


class CleanupPreviewIn(BaseModel):
    days: dict


class CleanupRunIn(BaseModel):
    before: dict
    ids: list[str] = Field(min_length=1, max_length=20000)


@app.get("/api/tasks")
async def list_tasks():
    with closing(db()) as c:
        return {"tasks": tasks.listing(c), "runs": tasks.runs(c), "cleanup": await helper_client.cleanup_status(),
                "runner": scripts.runner()}


@app.post("/api/tasks", status_code=201)
def create_task(t: TaskIn):
    with closing(db()) as c:
        with history.track(c, f"Added the task {t.title}"):
            return tasks.save(c, None, t.title, t.kind, t.spec, t.schedule, t.tz)


@app.put("/api/tasks/{tid}")
def update_task(tid: str, t: TaskIn):
    with closing(db()) as c:
        with history.track(c, f"Changed the task {t.title}"):
            return tasks.save(c, tid, t.title, t.kind, t.spec, t.schedule, t.tz)


@app.post("/api/tasks/{tid}/switch", status_code=204)
def switch_task(tid: str, body: SwitchIn):
    with closing(db()) as c:
        with history.track(c, f"Turned {'on' if body.on else 'off'} the task {tasks.get(c, tid)['title']}"):
            tasks.switch(c, tid, body.on, body.version)


@app.post("/api/tasks/{tid}/run", status_code=202)
def run_task(tid: str):
    with closing(db()) as c:
        task = tasks.get(c, tid)
    tasks.run_now(task)


@app.delete("/api/tasks/{tid}", status_code=204)
def delete_task(tid: str):
    with closing(db()) as c:
        with history.track(c, f"Deleted the task {tasks.get(c, tid)['title']}"):
            tasks.delete(c, tid)


@app.post("/api/cleanup/preview")
async def cleanup_preview(body: CleanupPreviewIn):
    """What would be deleted. Deletes nothing."""
    return await helper_client.cleanup_preview(body.days)


@app.post("/api/cleanup/run", status_code=202)
def cleanup_run(body: CleanupRunIn):
    """Delete these items of a preview. The helper checks each one again."""
    tasks.run_cleanup(body.before, body.ids)


# ---------- widget types ----------

@app.get("/api/widget-defs")
def list_defs():
    with closing(db()) as c:
        return store.list_defs(c)


@app.delete("/api/widget-defs/{type_id}", status_code=204)
def delete_def(type_id: str):
    """Uninstall a plugin or delete an AI-made type (builtins can't be deleted)."""
    with closing(db()) as c:
        d = store.get_def(c, type_id, with_code=False)
        if not d:
            raise StoreError(f"widget type {type_id!r} not found")
        if d["source"] == "builtin":
            raise StoreError("builtin widget types cannot be removed")
        with history.track(c, f"Removed the widget type {d['name']}"):
            store.delete_def(c, type_id, source=d["source"])


# ---------- plugins (GitHub) ----------

class PreviewIn(BaseModel):
    """A URL, or the kind and id of an installed plugin to look for a newer version of it."""
    url: str = Field("", max_length=500)
    kind: str = Field("", max_length=20)
    id: str = Field("", max_length=60)
    tz: str = Field("UTC", max_length=60)


class InstallIn(BaseModel):
    url: str = Field(max_length=500)
    sha: str = Field(max_length=40)
    path: str = Field("", max_length=300)
    tz: str = Field("UTC", max_length=60)


@app.get("/api/plugins")
def list_plugins():
    with closing(db()) as c:
        return plugins.installed(c)


@app.post("/api/plugins/preview")
async def plugin_preview(body: PreviewIn):
    return await plugins.preview(body.url, body.tz, (body.kind, body.id) if body.id else None)


@app.post("/api/plugins/install")
async def plugin_install(body: InstallIn):
    return await plugins.install(body.url, body.sha, body.path, body.tz)


@app.get("/api/plugins/updates")
async def plugin_updates():
    return await plugins.check_updates()


@app.delete("/api/plugins/{kind}/{plugin_id}", status_code=204)
def plugin_remove(kind: str, plugin_id: str):
    plugins.remove(kind, plugin_id)


@app.get("/api/plugins/{kind}/{plugin_id}/export")
def plugin_export(kind: str, plugin_id: str):
    """Download a widget type, theme or task as a package that is ready to publish."""
    name, data = plugins.export(kind, plugin_id)
    return Response(data, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{name}.zip"'})


# ---------- widget instances ----------

class Widget(BaseModel):
    id: str | None = None
    title: str = "Widget"
    x: int = Field(0, ge=0)
    y: float = Field(0, ge=0, multiple_of=0.25)
    w: int = Field(3, ge=1, le=12)
    h: float = Field(2, ge=1, le=20, multiple_of=0.25)
    config: dict = {}


class Rect(BaseModel):
    id: str
    x: int
    y: float
    w: int
    h: float


@app.get("/api/widgets")
def list_widgets():
    with closing(db()) as c:
        return store.list_widgets(c)


@app.post("/api/widgets", status_code=201)
def create_widget(w: Widget):
    with closing(db()) as c:
        # Adding from the picker is the user's consent to the type's declared permissions.
        with history.track(c, f"Added {w.title}"):
            return store.create_widget(c, w.title, w.config, {"x": w.x, "y": w.y, "w": w.w, "h": w.h}, grant=True)


@app.put("/api/widgets/{wid}")
def update_widget(wid: str, w: Widget, by_widget: bool = False):
    """`by_widget`: the widget saved its own settings, which would only clutter the undo history."""
    with closing(db()) as c:
        with nullcontext() if by_widget else history.track(c, f"Changed the settings of {w.title}"):
            # Layout overlap is enforced client-side during drag; the grid UI never sends overlaps.
            return store.update_widget(c, wid, w.title, {"x": w.x, "y": w.y, "w": w.w, "h": w.h}, w.config,
                                       check_overlap=False)


@app.put("/api/layout", status_code=204)
def save_layout(rects: list[Rect], auto: bool = False):
    """`auto`: the page closed gaps by itself after another change."""
    with closing(db()) as c:
        with history.track(c, "Changed the layout", group="layout", window=history.LAYOUT_WINDOW, auto=auto):
            store.save_layout(c, [r.model_dump() for r in rects])


@app.post("/api/widgets/{wid}/grant")
def grant_widget(wid: str):
    """User clicked Allow. Not exposed to the AI."""
    with closing(db()) as c:
        with history.track(c, f"Allowed the permissions of {store.get_widget_row(c, wid)['title']}"):
            return store.grant_widget(c, wid)


class PageIn(BaseModel):
    url: str


@app.post("/api/widgets/{wid}/page")
def allow_page(wid: str, body: PageIn):
    """User approved the address of the web page this widget shows. Not exposed to the AI."""
    with closing(db()) as c:
        with history.track(c, f"Allowed {store.get_widget_row(c, wid)['title']} to show a web page"):
            return store.allow_page(c, wid, body.url)


@app.delete("/api/widgets/{wid}", status_code=204)
def delete_widget(wid: str):
    with closing(db()) as c:
        with history.track(c, f"Removed {store.get_widget_row(c, wid)['title']}"):
            store.delete_widget(c, wid)


# ---------- theme ----------

@app.get("/api/themes")
def list_themes():
    with closing(db()) as c:
        return store.list_themes(c)


@app.get("/api/theme")
def get_theme():
    """Active theme: {id, name, overrides, vars (effective tokens)}."""
    with closing(db()) as c:
        return store.active_theme(c)


@app.delete("/api/themes/{theme_id}", status_code=204)
def delete_theme(theme_id: str):
    with closing(db()) as c:
        with history.track(c, f"Removed the theme {(store.get_theme(c, theme_id) or {}).get('name', theme_id)}"):
            store.delete_theme(c, theme_id)


class ThemeIn(BaseModel):
    id: str
    overrides: dict[str, str] = {}


@app.put("/api/theme")
def put_theme(t: ThemeIn):
    with closing(db()) as c:
        name = (store.get_theme(c, t.id) or {}).get("name", t.id)
        with history.track(c, f"Switched the theme to {name}"):
            return store.set_active_theme(c, t.id, t.overrides)


# ---------- secrets (write-only) ----------

class SecretIn(BaseModel):
    value: str = Field(min_length=1, max_length=4096)


@app.get("/api/secrets")
def list_secrets():
    with closing(db()) as c:
        return store.secret_names(c)


@app.put("/api/secrets/{name}", status_code=204)
def set_secret(name: str, s: SecretIn):
    if not store.SECRET_NAME.match(name):
        raise HTTPException(400, "secret names are UPPER_SNAKE_CASE")
    with closing(db()) as c:
        c.execute("INSERT OR REPLACE INTO secrets VALUES (?,?)", (name, s.value))
        c.commit()


@app.delete("/api/secrets/{name}", status_code=204)
def delete_secret(name: str):
    with closing(db()) as c:
        c.execute("DELETE FROM secrets WHERE name=?", (name,))
        c.commit()


# ---------- per-widget storage ----------

class StorageIn(BaseModel):
    value: object = None


def check_key(key: str):
    if not (0 < len(key) <= 128):
        raise HTTPException(400, "storage key must be 1-128 chars")


@app.get("/api/widgets/{wid}/storage/{key:path}")
def storage_get(wid: str, key: str):
    check_key(key)
    with closing(db()) as c:
        r = c.execute("SELECT value FROM widget_storage WHERE wid=? AND key=?", (wid, key)).fetchone()
        return {"value": json.loads(r["value"]) if r else None}


@app.put("/api/widgets/{wid}/storage/{key:path}", status_code=204)
def storage_set(wid: str, key: str, body: StorageIn):
    check_key(key)
    value = json.dumps(body.value)
    if len(value) > STORAGE_MAX_VALUE:
        raise HTTPException(413, "storage value exceeds 64 KB")
    with closing(db()) as c:
        store.get_widget_row(c, wid)
        exists = c.execute("SELECT 1 FROM widget_storage WHERE wid=? AND key=?", (wid, key)).fetchone()
        count = c.execute("SELECT COUNT(*) FROM widget_storage WHERE wid=?", (wid,)).fetchone()[0]
        if not exists and count >= STORAGE_MAX_KEYS:
            raise HTTPException(413, f"widget storage is limited to {STORAGE_MAX_KEYS} keys")
        c.execute("INSERT OR REPLACE INTO widget_storage VALUES (?,?,?)", (wid, key, value))
        c.commit()


@app.delete("/api/widgets/{wid}/storage/{key:path}", status_code=204)
def storage_delete(wid: str, key: str):
    with closing(db()) as c:
        c.execute("DELETE FROM widget_storage WHERE wid=? AND key=?", (wid, key))
        c.commit()


# ---------- proxy ----------

@app.post("/api/widgets/{wid}/proxy")
async def proxy(wid: str, request: Request):
    req = await request.json()
    with closing(db()) as c:
        grants = store.effective_grants(c, store.get_widget_row(c, wid))
        names = grants["secrets"]
        values = {
            r["name"]: r["value"]
            for r in c.execute(f"SELECT name, value FROM secrets WHERE name IN ({','.join('?' * len(names))})", names)
        } if names else {}
    try:
        return await proxy_request(req, grants, values)
    except ProxyError as e:
        return JSONResponse({"detail": e.detail}, status_code=e.status)
    except Exception as e:  # network failures, timeouts, bad URLs
        return JSONResponse({"detail": f"upstream error: {type(e).__name__}: {e}"[:300]}, status_code=502)


# ---------- server capabilities for widgets ----------

def require_capability(c, wid, cap):
    if cap not in store.effective_grants(c, store.get_widget_row(c, wid)).get("capabilities", []):
        raise HTTPException(403, f"this widget has not been allowed to {store.CAPABILITIES[cap]}")


@app.get("/api/widgets/{wid}/system")
async def widget_system(wid: str, request: Request):
    with closing(db()) as c:
        require_capability(c, wid, "system")
    data = await asyncio.get_running_loop().run_in_executor(system.EXECUTOR, system.snapshot)
    return system.with_address(data, request.url.hostname)


class PingIn(BaseModel):
    urls: list[str] = Field(max_length=40)


@app.post("/api/widgets/{wid}/ping")
async def widget_ping(wid: str, body: PingIn):
    with closing(db()) as c:
        require_capability(c, wid, "ping")
    urls = [u for u in body.urls if isinstance(u, str) and u.startswith(("http://", "https://")) and len(u) < 500]
    return await system.ping(urls)


@app.get("/api/widgets/{wid}/containers")
async def widget_containers(wid: str):
    with closing(db()) as c:
        require_capability(c, wid, "containers")
    return await helper_client.containers()


@app.get("/api/widgets/{wid}/logs")
async def widget_logs(wid: str, container: str, tail: int = 100, since: int = 0):
    with closing(db()) as c:
        require_capability(c, wid, "logs")
    return await helper_client.logs(container, tail, since)


@app.get("/api/widgets/{wid}/data")
def widget_data(wid: str, name: list[str] = Query(max_length=50)):
    """Values published by scripts: {name: {value, time} or null}."""
    with closing(db()) as c:
        require_capability(c, wid, "data")
    return scripts.published(name)


# ---------- widget editor ----------

@app.get("/api/widgets/{wid}/source")
def widget_source(wid: str):
    with closing(db()) as c:
        row = store.get_widget_row(c, wid)
        w = store.row_to_widget(c, row)
        t = w["config"].get("type")
        d = store.get_def(c, t) if t else None
        users = sum(1 for x in store.list_widgets(c) if x["config"].get("type") == t) if t else 1
    manifest = store.editable_manifest(d) if d else {"name": w["title"], "size": {"w": w["w"], "h": w["h"]},
                                                    "permissions": dict(store.EMPTY_PERMS), "props": {}}
    return {"widget": w, "type": t, "source": d["source"] if d else None, "revision": d["revision"] if d else 0,
            "manifest": manifest, "code": d["code"] if d else "", "instances": users,
            # builtin/installed types are copied on save; AI-made ones change for every instance
            "copy_on_save": not d or d["source"] != "ai"}


class SourceIn(BaseModel):
    manifest: dict
    code: str = Field(max_length=store.MAX_CODE)


@app.put("/api/widgets/{wid}/source")
def save_widget_source(wid: str, body: SourceIn):
    with closing(db()) as c:
        with history.track(c, f"Edited the code of {store.get_widget_row(c, wid)['title']}"):
            return store.save_widget_source(c, wid, body.manifest, body.code)


class EditChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    manifest: dict
    code: str = Field(max_length=store.MAX_CODE)
    errors: list[str] = []


@app.get("/api/widgets/{wid}/edit-chat")
def widget_edit_history(wid: str):
    with closing(db()) as c:
        store.get_widget_row(c, wid)
        return ai_edit.load_history(c, wid)


@app.delete("/api/widgets/{wid}/edit-chat")
def widget_edit_clear(wid: str):
    with closing(db()) as c:
        store.get_widget_row(c, wid)
        ai_edit.clear_history(c, wid)
    return {"ok": True}


@app.post("/api/widgets/{wid}/edit-chat")
async def widget_edit_chat(wid: str, body: EditChatIn):
    with closing(db()) as c:
        row = store.get_widget_row(c, wid)
    draft = {"manifest": body.manifest, "code": body.code, "type_id": json.loads(row["config"]).get("type")}

    async def events():
        async for ev in ai_edit.edit_chat(wid, draft, body.message, [str(e) for e in body.errors]):
            yield f"data: {json.dumps(ev)}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# Unsaved drafts rendered in the editor's preview. Kept in memory briefly; the preview frame calls
# the SDK as the real widget instance, so it has exactly that widget's grants (new hosts in a draft
# only work after saving and allowing them).
PREVIEWS: dict[str, dict] = {}
PREVIEW_TTL, PREVIEW_MAX = 1800, 50


class PreviewIn(BaseModel):
    code: str = Field(max_length=store.MAX_CODE)


@app.post("/api/widgets/{wid}/preview")
def create_preview(wid: str, body: PreviewIn):
    with closing(db()) as c:
        store.get_widget_row(c, wid)
    now = time.time()
    for k in [k for k, v in PREVIEWS.items() if now - v["t"] > PREVIEW_TTL]:
        del PREVIEWS[k]
    while len(PREVIEWS) >= PREVIEW_MAX:
        del PREVIEWS[min(PREVIEWS, key=lambda k: PREVIEWS[k]["t"])]
    token = pysecrets.token_urlsafe(16)
    PREVIEWS[token] = {"wid": wid, "code": body.code, "t": now}
    return {"url": f"/frame-preview/{token}"}


@app.get("/frame-preview/{token}")
def frame_preview(token: str, request: Request):
    p = PREVIEWS.get(token)
    if not p or time.time() - p["t"] > PREVIEW_TTL:
        raise HTTPException(404, "preview expired; press Preview again")
    return frame_response(p["code"], "preview", request)


# ---------- AI ----------

class AIConfigIn(BaseModel):
    provider: str
    model: str | None = None
    base_url: str | None = None
    effort: str | None = None
    api_key: str | None = Field(None, max_length=500)  # None = keep, "" = delete


@app.get("/api/ai/config")
def get_ai_config():
    with closing(db()) as c:
        return ai.get_config(c)


@app.put("/api/ai/config")
def put_ai_config(cfg: AIConfigIn):
    with closing(db()) as c:
        return ai.set_config(c, cfg.provider, cfg.model, cfg.base_url, cfg.effort, cfg.api_key)


@app.get("/api/chat")
def get_chat():
    with closing(db()) as c:
        return ai.display_history(c)


@app.delete("/api/chat", status_code=204)
def clear_chat():
    with closing(db()) as c:
        ai.clear_history(c)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    frame_errors: dict[str, str] = {}
    timezone: str | None = Field(None, max_length=60)  # of the browser, for schedules


@app.post("/api/chat")
async def post_chat(body: ChatIn):
    errors = {k[:20]: v[:300] for k, v in list(body.frame_errors.items())[:20]}

    async def events():
        async for ev in ai.chat(body.message, errors, body.timezone):
            yield f"data: {json.dumps(ev)}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# ---------- sandboxed frame ----------

FRAME_CSP = "; ".join([
    # Also when it is opened without our <iframe sandbox>: in a tab, or by a web page shown in a widget.
    "sandbox allow-scripts",
    "default-src 'none'",
    "script-src 'unsafe-inline'",
    "style-src 'unsafe-inline'",
    "img-src data: blob:",
    "font-src data: 'self' {fonts}",  # bundled fonts only (see frame())
    "media-src data: blob:",
    "connect-src 'none'",
    "frame-src 'none'",
    "form-action 'none'",
    "base-uri 'none'",
    "frame-ancestors 'self'",
])

# Widget base styles use theme tokens only; the active tokens are inlined before this.
FRAME_BASE_CSS = """
html, body { margin: 0; height: 100%; }
/* For bars and dots: a warning colour dark enough for text on white looks like brown in a shape. */
:root { --warning-fill: var(--warning); }
@supports (color: oklch(from red l c h)) { :root { --warning-fill: oklch(from var(--warning) max(l, .68) max(c, .14) h); } }
* { scrollbar-width: thin; scrollbar-color: color-mix(in srgb, var(--muted) 45%, transparent) transparent; }
body { background: transparent; color: var(--text); font: 14px var(--font);
  padding: 0 12px 12px; box-sizing: border-box; overflow: auto;
  display: flow-root; /* or the first element's top margin pushes the body down, which adds a scrollbar */ }
* { box-sizing: border-box; }
a { color: var(--accent); }
h1, h2, h3 { font-family: var(--font-display); }
.muted { color: var(--muted); }
.error { color: var(--danger); }
.label { font: 11px var(--label-font); text-transform: var(--label-case); letter-spacing: var(--label-tracking);
  color: var(--muted); }
"""


@app.get("/frame/{wid}")
def frame(wid: str, request: Request):
    with closing(db()) as c:
        row = store.get_widget_row(c, wid)
        t = json.loads(row["config"]).get("type")
        d = t and store.get_def(c, t)
    return frame_response(d["code"] if d else '<p class="muted">Empty widget</p>', t or "widget", request)


def frame_response(code: str, title: str, request: Request) -> HTMLResponse:
    """A sandboxed widget document: theme tokens, base styles and the SDK, then the widget's code."""
    with closing(db()) as c:
        theme = store.theme_css(store.active_theme(c)["vars"])
    doc = (
        '<!doctype html><html><head><meta charset="utf-8">'
        f"<title>{html.escape(title)}</title>"
        f"<style>{FONTS_CSS}{theme}{FRAME_BASE_CSS}</style><script>{SDK_JS}</script></head>"
        f"<body>{code}</body></html>"
    )
    return HTMLResponse(doc, headers={
        # Only this server's /fonts/ path; widgets still cannot reach anything else.
        "Content-Security-Policy": FRAME_CSP.format(fonts=f"{str(request.base_url).rstrip('/')}/fonts/"),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    })


def _asset_version() -> str:
    """Short hash of every file under static/: changes whenever any of them changes."""
    h = hashlib.sha256()
    for f in sorted(p for p in STATIC.rglob("*") if p.is_file()):
        h.update(str(f.relative_to(STATIC)).encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:12]


ASSET_VERSION = _asset_version()
INDEX_HTML = (STATIC / "index.html").read_text().replace("{{v}}", ASSET_VERSION)


@app.get("/")
def index():
    # Inline the active theme so the first paint already has the right colors.
    with closing(db()) as c:
        css = store.theme_css(store.active_theme(c)["vars"])
    return HTMLResponse(INDEX_HTML.replace("<!--THEME-->", f'<style id="theme-vars">{css}</style>'),
                        headers={"Cache-Control": "no-store"})


@app.get("/edit/{wid}")
def editor_page(wid: str):
    return index()


app.mount("/", StaticFiles(directory=STATIC), name="static")
