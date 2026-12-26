# Changelog

## Unreleased

- **Web pages in widgets.** Ask the assistant for a widget that shows one of your apps, then approve its address on the
  dashboard. Each approval is for one exact address in one widget. Some sites refuse to be shown inside another page.
- Widget code stays sandboxed when its address is opened directly.

## 1.0.1

- **Crypto prices, redesigned.** The week's chart is wider and has its own colour and a line for where the week began, separate
  from the 24-hour change. Unknown coins are named instead of left out, a failed refresh shows one short note instead of a
  growing list, and the widget waits when CoinGecko is busy and pauses while the page is hidden.

## 1.0.0

**Everything except the core can now be changed from the dashboard**: by you, by the assistant, or with a plugin.

What changes when you upgrade:

- **Your dashboard, password and settings stay as they are.** Nothing new runs until you turn it on.
- **Containers, cleanup and scripts need two optional extra containers.** Get the current `compose.yaml` and
  start the parts you want: `docker compose --profile helper --profile scripts up -d`. Without them, LabCanvas works as before.
- *Install from GitHub* moved from *Add widget* to the new **Plugins** button.
- Removing a widget keeps its stored data until the history no longer needs it. *Clear history* deletes it right away.

New:

- **History and undo** for widgets, layout, themes and tasks. One assistant request is one step, and a removed
  widget comes back with its data.
- **Containers and logs.** Two new widgets, **Containers** and **Container logs**, and two permissions
  so the assistant can build its own. LabCanvas itself still has no access to Docker: the helper does.
- **Scheduled tasks and cleanup.** Clean up old Docker build cache, unused images and logs, or call a URL,
  once or on a schedule. A cleanup shows what it would delete first, and tasks run only after you turn them
  on. Cleanup is off until you allow it in the helper's part of `compose.yaml`.
- **Scripts: back-end services and hardware.** Small Python programs that run on a schedule or all the time,
  sealed off from your server. They can read sensors, contact the hosts you allow and publish values for widgets.
- **Plugins for everything.** Install themes, scripts and other tasks from GitHub, not only widgets. LabCanvas warns
  you before anything is installed or updated, and scripts and tasks stay off until you review them. What you made can be
  downloaded as a plugin too.
- **All your drives in Docker.** Share a folder of each drive under `/drives/<name>` and the Disks widget shows it by
  that name. If only LabCanvas's own drive is visible, the widget now says so. `LABCANVAS_DISK_PATHS` still works.
- **Clearer Cadmium theme.** Orange no longer looks like the red for errors, small text is darker, and white cards stand
  out from the page. Services now shows a cross when something is down, not only another colour, and no longer cuts names off.
- **Right numbers in Docker.** System info showed the container's own process count and address. It now shows the
  machine's threads, and the address you open LabCanvas with.
- Widgets no longer get a scrollbar for a few empty pixels, and scrollbars follow the theme.
- The assistant can write tasks and scripts. It can't turn them on, run them or install plugins.
- For widget authors: `hosted.data()`, `hosted.containers()`, `hosted.logs()`, and `hosted.every()`,
  which pauses while the page is hidden.
- Widgets, scripts and tasks can send a `Cookie` header to the hosts you allowed, for apps that sign in with one.

Security fix:

- Headers, which can contain secrets, were sent along when an allowed site redirected to another allowed port of the
  same host, or from https to http. They are now dropped. All earlier versions are affected.

## 0.4.0

**Security release: LabCanvas now has a login.** Until now, anyone who could reach it could change the
dashboard and spend your AI key. Please update.

What changes when you upgrade:

- **Choose a password.** LabCanvas asks for one the first time you open it after the update. Do it right
  away: whoever opens it first sets it. Or set `LABCANVAS_PASSWORD` before updating.
- **Your dashboard stays as it is**: widgets, themes, secrets and chats are kept.
- **Already behind a login** (Authelia, Authentik, Cloudflare Access, …)? Set `LABCANVAS_AUTH=off`.
- **Scripts that call the API** need a session cookie, and an `X-LabCanvas: 1` header for changes.

New:

- One password for the dashboard. Devices stay signed in for 30 days after their last visit. Change the
  password or sign out under *Account*; changing it signs out every other device.
- Protection against password guessing: growing waits per address, an overall limit that also stops
  attacks from many addresses, and no easy passwords. An attack can't lock out devices you already use.
- Forgot the password? `docker exec labcanvas python -m app.auth reset`

## 0.3.1

- Cadmium theme: widget cards have a soft drop shadow.

## 0.3.0

- Grid: heights now snap to quarter rows, neighbours move out of the way instead of blocking a resize,
  and gaps close by themselves. Double-click a widget's corner to fit it to its content. Existing
  layouts are kept, except that vertical gaps close the first time you open the dashboard.
- Fix: widgets in short cards were pushed down and cut off. Services, Processor, Memory and CPU
  temperature now use the full width of their card.
- New theme: **Cadmium**, minimal white with hairline cards, mono labels and one orange accent, set in the bundled Geist font.
  Themes can set a separate button radius with `--button-radius`.
- Works on phones: widgets stack in one or two columns, the assistant opens full screen and touch
  scrolling no longer starts a drag. Your desktop layout is unchanged.
- New app icon and favicon. LabCanvas is now an installable app (PWA) with an offline page when the
  server can't be reached. Installing needs https:// (or localhost).
- The widget editor's AI chat is saved per widget, so you can come back later, or from another
  device, and keep refining. **New** starts over.

## 0.2.0

- Renamed from Hosted to **LabCanvas** (repo, Docker image `ghcr.io/shahnshahmalik/labcanvas`,
  `LABCANVAS_*` environment variables; the old `HOSTED_*` names still work).
  Existing installs keep working: point the new image at your existing data volume
  (e.g. `-v hosted-data:/data`) to keep your dashboard.
- Widget editor: a ✎ button on every widget opens its code (70%) next to an AI chat (30%). The AI
  edits the draft with exact find/replace edits, you preview it in the real sandbox and save.
  Built-in and installed widgets are copied on first save; drafts survive a page reload.

## 0.1.1

- Fix: after upgrading, browsers could keep running the previous version's scripts and styles
  (for example system widgets showing "unknown call system"). Scripts and stylesheets are now
  loaded with a content-hash version, cached long-term, and always refreshed after an upgrade.

## 0.1.0 (first public release)

- 12-column drag-and-resize grid with persistence in SQLite
- Sandboxed widget runtime: opaque-origin iframes, strict CSP, `hosted` SDK over postMessage
- Outbound proxy with per-widget host, secret and capability grants; write-only secrets
- AI assistant (Anthropic, OpenAI, Ollama) that creates widgets, arranges the layout and sets themes
- 14 built-in widgets, including live system stats and a homepage-style Services widget
- Themes as token files: Neon Grid (default), Midnight, Paper, Ember; bundled fonts
- Install widgets from GitHub (pinned to a commit, with update checks) and export any widget as a zip
- Docker image for amd64 and arm64 (Raspberry Pi 4/5)
