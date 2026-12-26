# Widget runtime

## Package format

A plugin is a folder with a `manifest.json`. Its `kind` says what else belongs to it:

| `kind` | what is in the folder |
|---|---|
| `"widget"` (or no `kind`) | `index.html`, see below |
| `"theme"` | nothing else; the manifest has `vars`, see [Themes, scripts and other tasks](#themes-scripts-and-other-tasks) |
| `"task"` | `script.py` if the task is a script; the manifest has `task` |

The widget format is used everywhere:

| source | where it comes from | who may change it |
|---|---|---|
| `builtin` | `widgets/<id>/` in this repo, seeded on startup | only by editing the repo |
| `ai` | written by the assistant (`save_widget_type` tool) | the assistant |
| `installed` | a GitHub repo/folder, pinned to a commit and recorded in `origin` | only by updating from GitHub |

Each type has a `revision` that increases on every change; open instances reload automatically.
Permissions are always granted per instance by the user (the picker's Add, or the Allow bar),
whoever wrote the widget, and a new version can never silently widen access.

## Publishing a plugin

1. Build it: write the files by hand, or ask the assistant to make one.
2. Export it: **Plugins → Share what you made → Download .zip** gives you the folder with a `README.md`.
   Fill in `author` and bump `version` in the manifest. Check that no password or private address is in it.
3. Publish it: push the folder to a GitHub repository. One plugin per repo (files at the root)
   or a collection (one folder per plugin, up to 3 levels deep) both work. A widget and the script
   it needs belong in one repo: *Install all* installs them together.
4. Share the link. Others paste it under **Plugins**, using any of:
   - `https://github.com/you/repo` (default branch; shows every plugin in the repo)
   - `https://github.com/you/repo/tree/v1.0/weather-pro` (a tag or branch, one folder)
   - `https://github.com/you/repo/blob/main/weather-pro/manifest.json`

How installing works:

- **Preview, then install the same commit.** The preview resolves the branch/tag to a commit SHA
  and shows name, author, version, permissions and a source link. A warning asks the user whether
  they trust the owner. Install fetches exactly that commit, so what the user reviewed is what runs.
- **Updates.** "Check for updates" compares each installed plugin's commit with the latest commit
  of the branch/tag it was installed from. Updating keeps the widget id and every placed instance;
  any newly requested hosts or secrets show an Allow bar instead of being granted silently. Updating a task
  keeps the title and schedule the user chose, and turns it off if it does something else now. A task whose
  code or request the user changed is theirs, and gets no more updates.
- **Ids.** The manifest `id` (or folder name) is used; if taken, it is prefixed with the GitHub
  owner (e.g. `acme-weather`). Reinstalling from the same repo/folder updates the same id.
- **Private repos** need a `GITHUB_TOKEN` secret; the server sends it only to GitHub's API and raw
  file hosts, never to widgets.
- Limits: `index.html` up to 200 KB, `script.py` up to 64 KB, `manifest.json` up to 64 KB, 50 packages per preview. Branch
  names containing `/` aren't supported in URLs; use a tag or another branch.

## manifest.json

```json
{
  "id": "weather",
  "name": "Weather",
  "description": "Shown in the picker",
  "version": "1.2.0",
  "author": "Your Name",
  "homepage": "https://github.com/you/labcanvas-widgets",
  "license": "MIT",
  "size": { "w": 3, "h": 3 },
  "permissions": { "hosts": ["api.open-meteo.com", "*.example.com", "192.168.1.5:8080"], "secrets": ["API_KEY"] },
  "props": { "city": { "type": "string|number|boolean|select", "label": "City", "default": "Berlin", "options": [] } }
}
```

`permissions.capabilities` asks for server-provided abilities: `system` (read CPU, memory, disk,
temperature and host info), `ping` (check whether URLs respond; status and latency only),
`containers` (names, images, status, ports) and `logs` (the log of every container, which can contain
private data), and `data` (the values the user's scripts publish). `containers` and `logs` need the
optional helper, `data` needs the script runner. `page` lets the widget show a web page; the user
approves its exact address. Like hosts and secrets, the user approves
capabilities per widget.

Prop types: `string`, `text` (multi-line), `number`, `boolean`, `select` (with `options`).

Host patterns without a port allow only 80/443. `*.x.com` matches subdomains, not `x.com`.

## index.html

An HTML fragment placed in `<body>`. The SDK is available as `window.hosted`:

| API | |
|---|---|
| `await hosted.ready` | resolves (to `hosted`) once props/theme arrive |
| `hosted.props` / `hosted.onProps(fn)` | instance settings (manifest defaults merged) |
| `await hosted.fetch(url, {method, headers, body})` | proxied request → `{ok, status, headers, text(), json(), dataUrl()}` |
| `"{{secret.NAME}}"` | placeholder in url/headers/body, filled in server-side |
| `hosted.hasSecret(name)` | whether a granted secret is set (value never exposed) |
| `hosted.storage.get/set/remove(key)` | per-instance JSON KV (64 KB/value, 100 keys) |
| `hosted.setProps(partial)` | persist settings from inside the widget |
| `hosted.openUrl(url)` | open an http(s) link in a new tab; only honoured during a real user click |
| `await hosted.system()` | host stats: cpu, memory, disks, io, temps, info (needs capability `system`) |
| `await hosted.ping(urls)` | `[{url, ok, status, ms}]`, reachability only (needs capability `ping`) |
| `await hosted.containers()` | `[{id, name, image, state, status, health, created, project, ports}]` (needs capability `containers`) |
| `await hosted.logs(name, {tail, since})` | `{container, lines: [{time, stream, text}], truncated}`; `tail` up to 500, `since` in Unix seconds (needs capability `logs`) |
| `await hosted.data(name)` | `{value, time}` last published by a script under that name, or `null`; with a list of names, `{name: …}` (needs capability `data`) |
| `await hosted.page(url)` | shows a web page in place of the widget; `false` until the user has approved that exact address, `null` shows the widget again (needs capability `page`) |
| `hosted.every(ms, fn)` | run `fn` now and every `ms`, pausing while the page is hidden; returns a stop function |
| `hosted.sparkline(values, opts)` | inline SVG sparkline string (`width`, `height`, `color`, `min`, `max`, `fill`) |
| `hosted.formatBytes(n)` | `1536` → `"1.5 KB"` |

Style widgets only with theme tokens (see `themes/README.md`), e.g. `var(--text)`, `var(--surface)`,
`var(--accent)`, `var(--font-display)`; they are set on `:root` and update live when the user
switches themes. `.muted`, `.error` and `.label` classes are predefined. Uncaught errors are shown on the widget.

## Themes, scripts and other tasks

`name`, `description`, `version`, `author`, `homepage` and `license` work as for widgets.

```json
{ "kind": "theme", "name": "Forest", "vars": { "--accent": "#7ddf9a", "--bg": "#0b130e" } }
```

The tokens are listed in [themes/README.md](themes/README.md).

```json
{
  "kind": "task",
  "name": "Room sensor",
  "task": {
    "kind": "script",
    "schedule": "always",
    "spec": { "devices": ["/dev/i2c-1"], "hosts": ["api.example.com"], "secrets": ["MY_TOKEN"] }
  }
}
```

The code is in `script.py`; what it can use is in the README under [Scripts](README.md#scripts). `schedule` is
`"always"` (scripts only) or a cron expression, in the time zone of whoever installs it. The other kinds of task are
`"request"` with `{"method", "url", "headers", "body"}` and `"cleanup"` with `{"days": {"build-cache": 7}}`
(also `images` and `logs`). Never put a password in a manifest: use `{{secret.NAME}}`, and each user sets their own.

## Security model

- Frame: `sandbox="allow-scripts"` (opaque origin: no cookies, storage, or parent DOM) and a
  CSP of `default-src 'none'; connect-src 'none'; img-src data: blob:` ... so the widget has no
  direct network access. Images from the network must come through `hosted.fetch` + `dataUrl()`.
- The dashboard identifies callers by `event.source` window, so a widget can't act as another.
- Grants are snapshotted from the manifest when the user adds the instance; the proxy enforces
  `grants ∩ current manifest`, so a redefined widget can never silently gain hosts or secrets.
  `PUT /api/widgets/{id}` cannot change grants or the widget type.
- Proxy: http(s) only, no URL credentials, redirects re-checked per hop (headers dropped
  cross-host), 2 MB / 10 s limits, secret values redacted from responses. A public hostname
  may not resolve to loopback/private/link-local addresses (DNS-rebinding guard); LAN names
  (`.lan`, `.local`, `.home.arpa`, bare names) and IP literals may resolve privately; loopback
  must be granted literally (`localhost`, `127.0.0.1`).

- Containers: LabCanvas has no access to Docker. The helper (`app/helper.py`) holds the socket, has no
  network, and answers two read-only questions over a private Unix socket. It leaves out environment
  variables, labels and mounts.
- Web pages (capability `page`): the dashboard draws the page, never the widget, whose own CSP keeps
  `frame-src 'none'`. The user approves one exact address per widget, because a widget that could
  choose addresses could send data in them. The page keeps its own origin, so its logins work. It
  can't read or replace the dashboard, and the dashboard's own address is refused. `/frame/` responses
  carry `sandbox allow-scripts` themselves, so a page can't load widget code with the dashboard's origin.
- Undo (`app/history.py`) can't widen access: it only brings back permissions the user had approved,
  and a widget still can't use more than its current manifest declares. The AI has no undo tool.

### Known residual risks

- **Self-navigation**: no sandbox flag or CSP directive stops a frame from navigating itself, so
  a malicious widget can leak data it was *legitimately given* (props, granted-host responses,
  its storage) once via `location = "https://evil/?…"`. The dashboard detects the second frame
  load, blanks the frame and flags it — but the request has already been sent. Secrets never
  enter the frame, so they can't leak this way. Container logs do, so allow `logs` only for widgets
  whose code you trust.
- **Web pages** are ordinary websites: one can follow links, and show anything inside its box, such as a
  fake login. Approve only sites you trust.
- DNS check-then-connect is not pinned (TOCTOU) — a fast-flipping rebind could slip through.
- There is one password and no roles: anyone signed in can use everything, including the AI chat
  (which spends the configured provider key).

## AI assistant

The assistant (`app/ai.py`, tools in `app/ai_tools.py`, prompt in `app/prompt.md`) can create
`ai` widget types, add/arrange/remove widgets and set the theme. It cannot grant permissions:
widgets it adds start with no access and show an Allow bar. Provider keys are stored server-side
in `settings` (not in `secrets`, so no widget can ever be granted them) and are never returned
by the API.
