"""Install plugins from GitHub: widgets, themes and tasks (which includes scripts).

A package is a folder with a manifest.json. What else is in it depends on its "kind":
  widget  index.html (the same layout as widgets/<id>/). The default, so "kind" can be left out
  theme   nothing; the manifest has "vars"
  task    the manifest has "task": {kind, schedule, spec}; the code of a script is in script.py
A URL may point at one package or at a folder/repo containing several (a collection).

Everything is pinned to a commit SHA: preview shows what is at a commit, install fetches
exactly that commit, so what the user reviewed is what gets installed. The server only ever
talks to api.github.com and raw.githubusercontent.com; the URL is parsed into owner/repo/ref/
path, never fetched directly.

Installing never lets anything run or reach anything: a widget still asks for its permissions, a
task stays off until the owner reviewed it (also after an update), and a theme isn't switched to.
"""

import asyncio
import io
import json
import os
import re
import zipfile
from contextlib import closing
from urllib.parse import quote

import httpx

from . import cron, history, store, tasks
from .store import StoreError

API = os.environ.get("LABCANVAS_GITHUB_API") or os.environ.get("HOSTED_GITHUB_API", "https://api.github.com")
RAW = os.environ.get("LABCANVAS_GITHUB_RAW") or os.environ.get("HOSTED_GITHUB_RAW", "https://raw.githubusercontent.com")
KINDS = ("widget", "theme", "task")
MAX_MANIFEST = 64 * 1024
MAX_ANSWER = 12 * 1024 * 1024  # the file list of a large repository
MAX_PACKAGES = 50
MAX_DEPTH = 3  # how deep below the given folder to look for packages

URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100}?)(?:\.git)?"
    r"(?:/(?:tree|blob)/([A-Za-z0-9._-]{1,100})(/[^?#]*)?)?/?(?:[?#].*)?$"
)
SEGMENT_RE = re.compile(r"^[A-Za-z0-9._ -]{1,100}$")


def parse_url(url: str) -> dict:
    """github.com/owner/repo[/tree|blob/<ref>[/path]] -> {owner, repo, ref|None, path}."""
    m = URL_RE.match((url or "").strip())
    if not m:
        raise StoreError("Use a GitHub URL like https://github.com/owner/repo or "
                         "https://github.com/owner/repo/tree/main/path/to/plugin")
    owner, repo, ref, path = m.group(1), m.group(2), m.group(3), (m.group(4) or "").strip("/")
    parts = [p for p in path.split("/") if p]
    if any(p in (".", "..") or not SEGMENT_RE.match(p) for p in parts):
        raise StoreError("invalid path in URL")
    if parts and parts[-1] in ("manifest.json", "index.html", "script.py"):  # a blob link to a package file
        parts = parts[:-1]
    return {"owner": owner, "repo": repo, "ref": ref, "path": "/".join(parts)}


def _headers(token):
    h = {"Accept": "application/vnd.github+json", "User-Agent": "labcanvas"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _token():
    with closing(store.db()) as c:
        r = c.execute("SELECT value FROM secrets WHERE name='GITHUB_TOKEN'").fetchone()
        return r["value"] if r else None


async def _get(client, url, token, what, limit=MAX_ANSWER):
    try:
        async with client.stream("GET", url, headers=_headers(token)) as r:
            body = b""
            async for part in r.aiter_bytes():
                body += part
                if len(body) > limit:  # stop here instead of filling the server's memory
                    raise StoreError(f"{what} is too large (at most {limit // 1024} KB)")
            r = httpx.Response(r.status_code, headers={k: v for k, v in r.headers.items() if k.startswith("x-")}, content=body)
    except httpx.HTTPError as e:
        raise StoreError(f"could not reach GitHub ({type(e).__name__})")
    if r.status_code == 404 or (r.status_code == 422 and "/commits/" in url):
        hint = "" if token else " Private repositories need a GITHUB_TOKEN secret (Secrets in the header)."
        raise StoreError(f"{what} not found.{hint}")
    if r.status_code in (403, 429) and r.headers.get("x-ratelimit-remaining") == "0":
        raise StoreError("GitHub rate limit reached; try again later or add a GITHUB_TOKEN secret.")
    if r.status_code == 401:
        raise StoreError("GitHub rejected the GITHUB_TOKEN secret.")
    if r.status_code >= 400:
        raise StoreError(f"GitHub error {r.status_code} for {what}")
    return r


async def resolve(client, owner, repo, ref, token) -> tuple[str, str]:
    """Return (ref, commit sha). No ref = the repository's default branch."""
    base = f"{API}/repos/{owner}/{repo}"
    if not ref:
        ref = (await _get(client, base, token, f"repository {owner}/{repo}")).json()["default_branch"]
    data = (await _get(client, f"{base}/commits/{quote(ref, safe='')}", token, f"ref {ref!r} in {owner}/{repo}")).json()
    sha = data.get("sha", "")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise StoreError("unexpected response from GitHub")
    return ref, sha


async def discover(client, owner, repo, sha, path, token) -> list[str]:
    """Folders at or below `path` (up to MAX_DEPTH levels) with a manifest.json that could be a package."""
    tree = (await _get(client, f"{API}/repos/{owner}/{repo}/git/trees/{sha}?recursive=1", token, "repository tree")).json()
    files = {t["path"] for t in tree.get("tree", []) if t.get("type") == "blob"}
    prefix = f"{path}/" if path else ""
    found = []
    for f in sorted(files):
        if f.rsplit("/", 1)[-1] != "manifest.json" or not f.startswith(prefix):
            continue
        folder = f[: -len("manifest.json")].rstrip("/")
        rel = folder[len(prefix):] if prefix else folder
        if rel.count("/") + (1 if rel else 0) <= MAX_DEPTH and all(SEGMENT_RE.match(p) for p in folder.split("/") if p):
            found.append(folder)
    if not found:
        trunc = " (the repository is too large to scan; link directly to a plugin folder)" if tree.get("truncated") else ""
        raise StoreError(f"no plugins (folders with a manifest.json) found at this location{trunc}")
    # The ones with code first: other tools have a manifest.json too, and there is a limit.
    return sorted(found, key=lambda d: not any((f"{d}/{n}" if d else n) in files for n in ("index.html", "script.py")))[:MAX_PACKAGES]


class NotAPlugin(StoreError):
    """A manifest.json of something else, e.g. a browser extension."""


async def fetch_package(client, owner, repo, sha, folder, token) -> dict:
    """{kind, manifest, code}, not validated yet."""
    async def raw(name, limit):
        p = f"{folder}/{name}" if folder else name
        r = await _get(client, f"{RAW}/{owner}/{repo}/{sha}/{quote(p)}", token, f"{folder or ''}/{name}".lstrip("/"), limit)
        try:
            return r.content.decode()
        except UnicodeDecodeError:
            raise StoreError(f"{name} is not a text file")

    where = f"{folder}/manifest.json".lstrip("/")
    text = await raw("manifest.json", MAX_MANIFEST)
    try:
        manifest = json.loads(text)
    except (ValueError, RecursionError):
        raise NotAPlugin(f"{where} is not valid JSON")
    if not isinstance(manifest, dict) or manifest.get("kind", "widget") not in KINDS:
        raise NotAPlugin(f"{where} is not a LabCanvas plugin; kind must be one of {', '.join(KINDS)}")
    kind, code = manifest.get("kind", "widget"), None
    if kind == "widget":
        try:
            code = await raw("index.html", store.MAX_CODE)
        except StoreError as e:
            raise NotAPlugin(str(e)) if "kind" not in manifest else e
    elif kind == "task" and isinstance(manifest.get("task"), dict) and manifest["task"].get("kind") == "script":
        code = await raw("script.py", tasks.MAX_SCRIPT)
    return {"kind": kind, "manifest": manifest, "code": code}


def validate(package: dict, name: str, tz: str) -> dict:
    """What would be stored. `name`: the fallback for a package without one."""
    m = package["manifest"]
    if store.HIDDEN.search(json.dumps(m, ensure_ascii=False)):
        raise StoreError("the manifest contains invisible characters that change how text is shown")
    try:
        info = store.validate_manifest({**m, "name": m.get("name") or name,
                                        **({} if package["kind"] == "widget" else {"permissions": {}, "props": {}, "size": {}})}, name)
        out = {"kind": package["kind"], "code": package["code"],
               **{k: info[k] for k in ("name", "description", "version", "author", "homepage", "license") if k in info}}
        if package["kind"] == "widget":
            if not package["code"].strip():
                raise StoreError("index.html is empty")
            return {**out, "manifest": info, "permissions": info["permissions"]}
        if package["kind"] == "theme":
            return {**out, "vars": store.validate_theme(m.get("vars")), "permissions": {}}
        t = m.get("task")
        if not isinstance(t, dict) or not isinstance(t.get("spec", {}), dict):
            raise StoreError('a task needs "task": {"kind", "schedule", "spec"}')
        spec = {**t.get("spec", {}), **({"code": package["code"]} if t.get("kind") == "script" else {})}
        _, kind, spec, schedule, tz = tasks.check(out["name"], t.get("kind"), spec, t.get("schedule"), tz)
        return {**out, "permissions": tasks.permissions(kind, spec),
                "task": {"kind": kind, "spec": spec, "schedule": schedule, "tz": tz,
                         "when": "Always running" if schedule == tasks.ALWAYS else cron.describe(schedule)}}
    except (AttributeError, TypeError, ValueError, KeyError, RecursionError) as e:
        if isinstance(e, StoreError):
            raise
        raise StoreError("the manifest is not valid")


# ---------- ids and origins ----------

def _slug(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    if not s or not s[0].isalpha():
        s = "w-" + s
    return s[:41].rstrip("-")


def _origin_key(o: dict) -> tuple:
    return (o.get("owner", "").lower(), o.get("repo", "").lower(), o.get("path", ""))


def installed(c) -> list[dict]:
    """Everything that came from GitHub, of every kind."""
    out = [{"kind": "widget", **{k: d.get(k) for k in ("id", "name", "description", "version", "author", "permissions", "origin")}}
           for d in store.list_defs(c) if d["source"] == "installed" and isinstance(d.get("origin"), dict)]
    out += [{"kind": "theme", "id": t["id"], "name": t["name"], "description": t["description"], "permissions": {},
             "version": t["origin"].get("version"), "author": t["origin"].get("author"), "origin": t["origin"]}
            for t in store.list_themes(c) if t["origin"]]
    return out + [{"kind": "task", "id": t["id"], "name": t["title"], "description": t["origin"].get("description", ""),
                   "version": t["origin"].get("version"), "author": t["origin"].get("author"), "origin": t["origin"],
                   "permissions": t["permissions"], "on": t["on"]} for t in tasks.listing(c) if t["origin"]]


def find_installed(c, owner, repo, path):
    key = (owner.lower(), repo.lower(), path)
    return next((p for p in installed(c) if _origin_key(p["origin"]) == key), None)


def _same_kind(existing, kind):
    if existing and existing["kind"] != kind:
        raise StoreError(f"this is a {kind} now, but you installed it as a {existing['kind']}; remove that one first")


def choose_id(c, kind: str, manifest: dict, owner: str, repo: str, folder: str) -> str:
    """Prefer the manifest's id, then the folder or repo name; prefix with the owner on collision."""
    taken = (lambda i: store.get_theme(c, i)) if kind == "theme" else (lambda i: store.get_def(c, i, with_code=False))
    base = _slug(str(manifest.get("id") or (folder.split("/")[-1] if folder else repo)))
    for cand in (base, _slug(f"{owner}-{base}")):
        if not taken(cand):
            return cand
    n = 2
    while taken(f"{base[:37]}-{n}"):
        n += 1
    return f"{base[:37]}-{n}"


# ---------- operations ----------

def _client():
    return httpx.AsyncClient(timeout=15.0, follow_redirects=True)


def _find(kind: str, id_: str) -> dict:
    with closing(store.db()) as c:
        p = next((p for p in installed(c) if (p["kind"], p["id"]) == (kind, id_)), None)
    if not p:
        raise StoreError("this plugin is not installed")
    return p


async def preview(url: str = "", tz: str = "UTC", update: tuple[str, str] | None = None) -> dict:
    """What is at a URL, or the newest version of an installed plugin (`update`: its kind and id)."""
    if update:
        loc = _find(*update)["origin"]
        url = f"https://github.com/{loc['owner']}/{loc['repo']}" + (f"/tree/{loc['ref']}" if loc.get("ref") else "")
    else:
        loc = parse_url(url)
    owner, repo, token = loc["owner"], loc["repo"], _token()
    async with _client() as client:
        ref, sha = await resolve(client, owner, repo, loc.get("ref"), token)
        folders = [loc["path"]] if update else await discover(client, owner, repo, sha, loc["path"], token)
        slots = asyncio.Semaphore(6)

        async def look(folder):
            item = {"path": folder, "source_url": f"https://github.com/{owner}/{repo}/tree/{sha}/{quote(folder)}".rstrip("/")}
            try:
                async with slots:
                    package = await fetch_package(client, owner, repo, sha, folder, token)
                p = validate(package, (folder.split("/")[-1] or repo)[:60], tz)
                with closing(store.db()) as c:
                    existing = find_installed(c, owner, repo, folder)
                _same_kind(existing, p["kind"])
                item.update({k: p[k] for k in ("kind", "name", "description", "version", "author", "permissions") if k in p},
                            code_bytes=len((p["code"] or "").encode()))
                if p["kind"] == "task":
                    item["task"] = {**p["task"], "spec": {k: v for k, v in p["task"]["spec"].items() if k != "code"}}
                if existing:
                    item["installed"] = {"sha": existing["origin"].get("sha"), "permissions": existing["permissions"]}
            except NotAPlugin as e:
                if not update and len(folders) > 1:
                    return None
                item["error"] = str(e)
            except StoreError as e:
                item["error"] = str(e)
            return item

        packages = [p for p in await asyncio.gather(*map(look, folders)) if p]
    if not packages:
        raise StoreError("no LabCanvas plugins found at this location")
    return {"owner": owner, "repo": repo, "ref": ref, "sha": sha, "url": url, "packages": packages}


async def install(url: str, sha: str, folder: str, tz: str = "UTC") -> dict:
    """Install (or update) the package at `folder` exactly as it is at commit `sha`. Returns {kind, id, name, updated}."""
    loc = parse_url(url)
    if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        raise StoreError("install needs the commit sha shown in the preview")
    folder = (folder or "").strip("/")
    if any(p in (".", "..") or not SEGMENT_RE.match(p) for p in folder.split("/") if p):
        raise StoreError("invalid package path")
    owner, repo, token = loc["owner"], loc["repo"], _token()
    async with _client() as client:
        package = await fetch_package(client, owner, repo, sha, folder, token)
    p = validate(package, (folder.split("/")[-1] or repo)[:60], tz)
    kind = p["kind"]
    with closing(store.db()) as c:
        existing = find_installed(c, owner, repo, folder)
        _same_kind(existing, kind)
        origin = {"owner": owner, "repo": repo, "path": folder, "sha": sha,
                  # keep tracking the branch/tag the user installed from, for update checks
                  "ref": loc["ref"] or (existing["origin"].get("ref") if existing else None)}
        if kind != "widget":  # a widget has these in its manifest
            origin.update({k: p[k] for k in ("description", "version", "author") if k in p})
        with history.track(c, f"{'Updated' if existing else 'Installed'} the {kind} {p['name']} from GitHub"):
            if kind == "task":
                id_ = _save_task(c, existing, p, origin)
            else:
                id_ = existing["id"] if existing else choose_id(c, kind, package["manifest"], owner, repo, folder)
                if kind == "theme":
                    store.save_theme(c, id_, p["name"], p["description"], p["vars"], "installed", json.dumps(origin))
                else:
                    store.save_def(c, id_, p["manifest"], p["code"], source="installed", origin=json.dumps(origin))
    return {"kind": kind, "id": id_, "name": p["name"], "updated": bool(existing)}


def _save_task(c, existing, p, origin) -> str:
    """An update keeps the title, time zone and schedule the owner chose. It turns the task off if it does something else now."""
    t, title = p["task"], p["name"]
    origin["schedule"] = t["schedule"]
    schedule, tz, tid = t["schedule"], t["tz"], None
    if existing:
        old = tasks.get(c, existing["id"])
        tid, title, tz = old["id"], old["title"], old["tz"]
        if old["schedule"] != old["origin"].get("schedule") and tasks.ALWAYS not in (old["schedule"], schedule):
            schedule = old["schedule"]
    return tasks.save(c, tid, title, t["kind"], t["spec"], schedule, tz, origin=origin)["id"]


async def check_updates() -> list[dict]:
    """For each installed plugin, compare its commit with the latest commit of the ref it tracks."""
    with closing(store.db()) as c:
        have = installed(c)
    token, out, latest = _token(), [], {}
    async with _client() as client:
        for p in have:
            o = p["origin"]
            key = (o["owner"], o["repo"], o.get("ref"))
            try:
                if key not in latest:
                    latest[key] = await resolve(client, o["owner"], o["repo"], o.get("ref"), token)
                ref, sha = latest[key]
                if sha != o.get("sha"):
                    out.append({"kind": p["kind"], "id": p["id"], "ref": ref, "current": o.get("sha"), "latest": sha})
            except StoreError as e:
                out.append({"kind": p["kind"], "id": p["id"], "error": str(e)})
    return out


def remove(kind: str, id_: str):
    p = _find(kind, id_)
    with closing(store.db()) as c:
        with history.track(c, f"Removed the {kind} {p['name']}"):
            if kind == "widget":
                store.delete_def(c, id_, source="installed")
            elif kind == "theme":
                store.delete_theme(c, id_)
            else:
                tasks.delete(c, id_)


# ---------- sharing ----------

README = """# {name}

{description}

A {kind} for [LabCanvas](https://github.com/shahnshahmalik/labcanvas).

## Install

Push this folder to a GitHub repository, then in LabCanvas open **Plugins** and paste the URL of the
repository or of this folder, e.g. `https://github.com/<you>/<repo>/tree/main/{id}`.

## What it can do

{permissions}
"""


def export(kind: str, id_: str) -> tuple[str, bytes]:
    """(name, zip) of something on this dashboard as a package that is ready to publish."""
    files = {}
    with closing(store.db()) as c:
        if kind == "widget":
            d = store.get_def(c, id_)
            if not d:
                raise StoreError(f"widget type {id_!r} not found")
            perms, folder, extra = d["permissions"], d["id"], {"size": d["size"], "permissions": d["permissions"], "props": d["props"]}
            files["index.html"] = d["code"]
        elif kind == "theme":
            d = store.get_theme(c, id_)
            if not d:
                raise StoreError("theme not found")
            perms, folder, extra = {}, d["id"], {"vars": d["vars"]}
        elif kind == "task":
            t = tasks.get(c, id_)
            o = t["origin"] or {}
            d = {"name": t["title"], **{k: o[k] for k in ("description", "version", "author") if k in o}}
            perms, folder = tasks.permissions(t["kind"], t["spec"]), _slug(t["title"])
            spec = dict(t["spec"])
            if t["kind"] == "script":
                files["script.py"] = spec.pop("code")
            extra = {"task": {"kind": t["kind"], "schedule": t["schedule"], "spec": spec}}
        else:
            raise StoreError("unknown kind of plugin")
    manifest = {"kind": kind, "id": folder, "name": d["name"], "description": d.get("description") or "",
                "version": d.get("version") or "1.0.0", "author": d.get("author") or "",
                **({k: d[k] for k in ("homepage", "license") if d.get(k)}), **extra}
    lines = [f"- Contacts `{h}`" for h in perms.get("hosts", [])] + [f"- Uses the secret `{s}`" for s in perms.get("secrets", [])] + \
        [f"- Controls the hardware `{x}`" for x in perms.get("devices", [])] + \
        [f"- Can {store.CAPABILITIES[x]}" for x in perms.get("capabilities", [])]
    files["manifest.json"] = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    files["README.md"] = README.format(name=d["name"], description=d.get("description") or "", id=folder, kind=kind,
                                       permissions="\n".join(lines) or "Nothing outside LabCanvas.")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files.items():
            z.writestr(f"{folder}/{name}", text)
    return folder, buf.getvalue()
