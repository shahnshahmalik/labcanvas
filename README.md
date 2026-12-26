<div align="center">

# LabCanvas

**A self-hosted dashboard you build by chatting with AI.**

Ask for a widget, a layout or a whole new look, and it appears on your dashboard,
running safely in a sandbox. Made for the homelab: light enough for a Raspberry Pi, no build step.

[![CI](https://github.com/shahnshahmalik/labcanvas/actions/workflows/ci.yml/badge.svg)](https://github.com/shahnshahmalik/labcanvas/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Docker image](https://img.shields.io/badge/ghcr.io-shahnshahmalik%2Flabcanvas-2496ED?logo=docker&logoColor=white)](https://github.com/shahnshahmalik/labcanvas/pkgs/container/labcanvas)

![LabCanvas dashboard with the Neon Grid theme](docs/screenshots/hero.png)

</div>

## Highlights

- **AI that builds your dashboard.** Bring your own Anthropic, OpenAI or Ollama key. The assistant
  writes new widgets, arranges the grid and designs themes, and it can't grant itself any access.
- **Edit any widget by chatting.** Open a widget's code next to an AI chat, preview the draft, save.
- **16 built-in widgets**, from live CPU, memory, disk and temperature stats to your containers and
  their logs, crypto charts and a homepage-style services launcher with up/down status.
- **Undo everything.** Go back to before any change, whether you or the assistant made it.
- **Schedules and cleanup.** Clear out old Docker build cache, unused images and logs, or call a URL on
  a schedule. You see what a cleanup would delete before anything happens.
- **Back-end scripts and hardware.** Let the assistant write a small Python service that reads a sensor or
  watches something day and night, and a widget that shows it. Scripts run sealed off from your server.
- **Sandboxed by design.** Every widget runs in an isolated iframe with no network access of its
  own. It can only reach the hosts, secrets and server features *you* approve, through a proxy.
- **Protected by a password**, with limits that stop guessing without locking you out.
- **Themes are just files.** Five built in (Neon Grid, Midnight, Paper, Ember, Cadmium), each a small JSON
  file of design tokens you can copy and edit, or let the AI design one for you.
- **Plugins from GitHub.** Paste a link to install widgets, themes, scripts and other tasks. You see what each
  one can do before you install it. Download what you made as a `.zip` and publish it for others.
- **Pi-friendly.** FastAPI + SQLite + Preact, no frontend build, multi-arch Docker image
  (amd64 and arm64).

## Quick start

```bash
docker run -d --name labcanvas -p 8080:8080 -v labcanvas-data:/data ghcr.io/shahnshahmalik/labcanvas:latest
```

Then open **http://localhost:8080** and choose a password. A fresh install starts with the Neon Grid theme and a starter
layout. To try the assistant, click **✦ Assistant**, open its settings and add your API key.

LabCanvas works on phones too and can be installed as an app (*Install* in Chrome or Edge, *Add to
Home Screen* on iOS). Browsers only offer installing over **https://** or on localhost, so put it
behind your reverse proxy with a certificate.

<details>
<summary><b>Docker Compose</b></summary>

```bash
curl -O https://raw.githubusercontent.com/shahnshahmalik/labcanvas/main/compose.yaml
docker compose up -d
```

See [`compose.yaml`](compose.yaml) for the optional host-disk mounts. Two optional parts are off by default:
[containers, logs and cleanup](#containers-and-logs), and [scripts](#scripts). To start both:

```bash
docker compose --profile helper --profile scripts up -d
```
</details>

<details>
<summary><b>Build from source / run without Docker</b></summary>

```bash
git clone https://github.com/shahnshahmalik/labcanvas && cd labcanvas
docker build -t labcanvas . && docker run -d -p 8080:8080 -v labcanvas-data:/data labcanvas
```

Or with plain Python 3.12+:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8080
```
</details>

## The assistant

![The assistant panel next to the dashboard](docs/screenshots/assistant.png)

Tell it what you want in plain words:

- *"Add a widget with the Bitcoin price in euros and a 30-day chart"*
- *"Put my system stats in one row at the top and make the clock smaller"*
- *"Design a warm light theme with rounded corners"*
- *"The weather widget shows an error, fix it"*

It works with **Anthropic** (Claude, the default is `claude-opus-5-5`), **OpenAI** or any
OpenAI-compatible API, and **Ollama** for fully local models. Your key stays on your server and
is only ever sent to the provider you picked.

The assistant can create widget types, add, move and remove widgets, and set or save themes. What
it **can't** do is grant permissions: a widget it adds that wants network access shows an
**Allow** bar, and nothing happens until you click it.

## Edit any widget with AI

![Editing the Weather widget: code on the left, AI chat on the right](docs/screenshots/editor.png)

Every widget has a **✎** button. It opens the widget's code with an AI chat beside it: describe
the change (*"make the numbers bigger"*, *"add a setting for the refresh interval"*), the
assistant edits the code, you press **Preview** to try your draft in the real sandbox, then
**Save**. Built-in and installed widgets are never modified: saving creates your own copy.

## History and undo

![The history dialog, with an assistant request that can be undone in one click](docs/screenshots/history.png)

*History* lists every change to widgets, layout, themes and tasks. **Undo** takes back the last one, and
**Undo to here** goes back several steps. One request to the assistant is one entry, however many
things it changed. Undoing is itself a change, so you can take that back too. A removed widget
comes back with its settings and what you stored in it.

LabCanvas keeps the last 200 changes. *Clear history* deletes them, along with the stored data of
widgets you have removed. Secrets and API keys are never part of the history.

## Containers and logs

![The Containers and Container logs widgets](docs/screenshots/containers.png)

The **Containers** and **Container logs** widgets, and any widget the assistant makes with the same
permissions, need the optional helper. With the [`compose.yaml`](compose.yaml) from this repo:

```bash
docker compose --profile helper up -d
```

Whoever controls Docker controls the whole machine, so LabCanvas itself never gets access to it. The
helper is a separate, tiny container that can only **list containers and read their logs**. It can't
start, stop or change a container, and it has no network. It uses no CPU unless asked. If you allow it,
it can also [clean up](#scheduled-tasks-and-cleanup).

Logs can contain passwords and other private data. Reading them is a separate permission, and you
allow it for each widget.

## Scheduled tasks and cleanup

![The preview of a cleanup: build cache, unused images and old logs, each with its size](docs/screenshots/cleanup.png)

Under *Tasks* you can set up things that run on their own, or ask the assistant: *"clean up old Docker
build cache every Sunday night"*. There are three kinds of task:

- **Clean up this server:** old Docker build cache, unused Docker images and old logs.
- **Call a URL:** a webhook, a health check, your home automation. It can use your secrets.
- **Run a script:** see [Scripts](#scripts).

A new or changed task does nothing until you have reviewed it and turned it on, and the assistant can't
do that for you. *Clean up now* cleans up once: you see the full list first and choose what goes.

Cleanup needs the [helper](#containers-and-logs), and is off until you allow it. In `compose.yaml`,
uncomment the lines marked *Cleanup*, then run `docker compose --profile helper up -d`.

| | Can be deleted | Always kept |
|---|---|---|
| **Build cache** | not used for the number of days you choose | cache in use |
| **Images** | older than that, and no container uses them, running or stopped | tags that look like a saved version (`rollback`, `pre`, `backup`, `old`, …) and images that may have been built on this machine |
| **Logs** | rotated files (`syslog.2.gz`) and archived journals older than that | logs being written to |

It never touches volumes or containers, and nothing newer than a day. Deleted things can't be brought back
with *History*. Tasks can't run commands on your server, and LabCanvas doesn't see or change its crons.

## Scripts

![Reviewing a script: its code, the hosts it can contact and the hardware it can use](docs/screenshots/script.png)

A widget only works while its page is open, and can't reach hardware. A script can: *"read the temperature
sensor on I2C every minute and show a widget with the last 24 hours"*. It is a bit of Python that runs on a
schedule or all the time and publishes values, which widgets show:

```python
import canvas, time

while True:
    with open("/sys/class/thermal/thermal_zone0/temp") as f:
        canvas.publish("cpu-temperature", int(f.read()) / 1000)
    time.sleep(10)
```

In a widget with the `data` permission, `await hosted.data("cpu-temperature")` returns `{value, time}`.

Scripts need the optional script runner. With the [`compose.yaml`](compose.yaml) from this repo:

```bash
docker compose --profile scripts up -d     # add --profile helper if you use the helper too
```

You see the code of a script, the hosts and secrets it can use and the hardware it can control before you turn
it on. Any change turns it off again. The runner is a separate container without a network, and every script
gets a user of its own in it:

| A script can | A script can't |
|---|---|
| contact the hosts you allowed, through LabCanvas | reach any other host, on the internet or at home |
| use the hardware you allowed | use other hardware, or disks |
| publish values and read them back | write files, or see your data, secrets or containers |
| use about 90 MB of memory, at low priority | start other programs or threads |

**Hardware:** list the devices under `devices:` of the `scripts` service in `compose.yaml`, e.g. `/dev/gpiochip0`
for GPIO or `/dev/i2c-1` for I2C. The libraries `gpiod` (version 2), `smbus2` and `pyserial` are included.

## Built-in widgets

| | Widget | What it shows |
|---|---|---|
| 🧭 | **Services** | Your self-hosted apps as icon tiles (dashboard-icons) with live up/down status |
| 🖥️ | **Processor** | Live CPU usage, per-core load, frequency, load average |
| 🧠 | **Memory** | Live RAM and swap usage with history |
| 💽 | **Disks** | Drive usage plus live read/write throughput |
| 🌡️ | **CPU temperature** | Live temperature with warning thresholds (Pi and Linux sensors) |
| 📦 | **Containers** | Your Docker containers with status, health and ports (needs the [helper](#containers-and-logs)) |
| 📜 | **Container logs** | A container's log, live, with a filter (needs the helper) |
| ℹ️ | **System info** | Hostname, OS, model, kernel, uptime, IP addresses |
| 📈 | **Crypto prices** | Prices, 24h change and 7-day sparklines (CoinGecko) |
| 💱 | **Exchange rates** | Daily ECB rates with change arrows (Frankfurter) |
| ⛅ | **Weather** | Current conditions and 3-day forecast (Open-Meteo) |
| 🕐 | **Clock** | Time and date, any time zone |
| ⏳ | **Countdown** | Days, hours, minutes to any date |
| 📝 | **Notes** | A sticky note that saves as you type |
| 📰 | **Hacker News** | Top, best, new, Ask or Show stories, click to open |
| 🐙 | **GitHub repo** | Stars, forks, issues and latest release |

None of them need an API key. Every widget has its own settings (⚙ on the card).

## Themes

![Cadmium, Paper and Ember themes](docs/screenshots/themes.png)

Switch themes from the menu in the header, or ask the assistant. Each theme is a JSON file of
design tokens in [`themes/`](themes/): colors, fonts, corner radius, card shapes, backdrop. To make
your own, copy one, change the values and restart. [`themes/README.md`](themes/README.md) lists
every token. The dashboard and all widgets style themselves only through these tokens, so a theme
file fully controls the look.

## Widgets: make, share, install

![The widget library with permissions and zip download](docs/screenshots/library.png)

A widget is a folder with two files, `manifest.json` (name, size, settings, permissions) and
`index.html`, using a small `hosted` SDK:

```html
<div id="out">Loading…</div>
<script>
  hosted.ready.then(async (h) => {
    const r = await h.fetch("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=eur");
    const { bitcoin } = await r.json();
    document.getElementById("out").textContent = `₿ ${bitcoin.eur.toLocaleString()} €`;
  });
</script>
```

The full manifest format and SDK reference are in [WIDGETS.md](WIDGETS.md).

## Plugins

![The warning before plugins from GitHub are installed](docs/screenshots/plugins.png)

Open **Plugins** and paste the link of a GitHub repository, or of a folder in it. It can contain widgets,
themes, scripts and other tasks, or several of them that belong together.

- **Only install plugins from people you trust.** Anyone can publish on GitHub, and nobody checks plugins for
  you. LabCanvas shows who a plugin comes from and what it can do before it installs it.
- **Installing doesn't turn anything on.** A theme isn't used until you choose it, and a script or other task
  stays off until you have reviewed it.
- **You get the version you looked at.** Plugins never update on their own. *Check for updates* shows what is
  new, with the same warning. A script or task that does something else after an update is off again.
- **Share yours:** *Share what you made* downloads a widget, theme or task as a folder that is ready for GitHub.
  Look through it for passwords first. The format is in [WIDGETS.md](WIDGETS.md#package-format).

## How the sandbox works

- Widgets run in `sandbox="allow-scripts"` iframes with an opaque origin and a strict
  Content-Security-Policy: no direct network, cookies, storage or access to the dashboard.
- All traffic goes through the server's proxy, which only allows the **hosts** the widget
  declared *and* you approved. **Secrets** (API keys) are written into requests by the server, so a
  widget never sees them. **Capabilities** such as reading system stats are approved the same way.
- A widget can show a **web page**, such as another app on your server, once you approve its exact address.
- A widget update can't quietly gain access: new permissions need your approval again.

Details and known limits are in [WIDGETS.md](WIDGETS.md#security-model) and
[SECURITY.md](SECURITY.md).

## Login

![The first visit: choosing a password](docs/screenshots/login.png)

LabCanvas has one password, chosen on the first visit. Whoever opens a new install first sets it, so
open it right after installing, or set `LABCANVAS_PASSWORD`.

- **Guessing doesn't work.** Each address gets 5 tries, then waits up to 15 minutes between tries. All
  unknown devices together get 100 wrong tries an hour, however many addresses they use. Passwords
  that are easy to guess are refused.
- **You don't get locked out.** Devices that are signed in keep working during an attack, and a device
  that has signed in before has its own limit. No limit lasts longer than an hour after the guessing stops.
- **Forgot the password?** Run `docker exec labcanvas python -m app.auth reset`, then open LabCanvas
  and choose a new one. Your dashboard stays as it is.
- **Already behind a login** (Authelia, Authentik, Cloudflare Access, …)? Set `LABCANVAS_AUTH=off`.

Use **https://** if you reach LabCanvas over the internet: without it, the password travels unencrypted.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `LABCANVAS_DB` | `/data/canvas.db` in Docker | SQLite database location |
| `LABCANVAS_PASSWORD` | not set | Sets the password; it can't be changed in the UI then |
| `LABCANVAS_AUTH` | `on` | `off` removes the login, for installs behind a proxy that has its own |
| `LABCANVAS_DISK_PATHS` | auto | Comma-separated mount points for the Disks widget. In Docker, share drives under `/drives` instead (see below) |

Everything else (AI provider, secrets, theme, layout) is set in the UI. What a brand-new install
starts with lives in [`defaults/dashboard.json`](defaults/dashboard.json).

<details>
<summary><b>Show host drives and hostname in Docker</b></summary>

CPU, memory and temperature already come from the host. A container only sees the drives you share with it, so
without this the Disks widget shows just the one with LabCanvas's data. Share one folder of each drive under
`/drives/<name>`. That is enough to read how full the drive is, and any folder will do, so pick an **empty** one:
LabCanvas could read the files in it. Drives formatted as ext4 have an empty `lost+found`.

```bash
docker run -d --name labcanvas -p 8080:8080 -v labcanvas-data:/data \
  --hostname "$(hostname)" \
  -v /mnt:/drives/System:ro -v /mnt/usb/lost+found:/drives/USB:ro \
  ghcr.io/shahnshahmalik/labcanvas:latest
```
</details>

## Roadmap

- [x] Login
- [ ] Several users
- [ ] Docker auto-discovery to fill the Services widget
- [ ] Dashboard export and import
- [ ] Streaming replies for OpenAI and Ollama
- [ ] A community widget gallery

Ideas and widget requests are welcome in [issues](https://github.com/shahnshahmalik/labcanvas/issues).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). There's no build step, so `uvicorn --reload` and a browser
refresh are all you need.

## License

[MIT](LICENSE). Bundled third-party components (Preact, htm, the Space Grotesk, Chakra Petch, Geist and
JetBrains Mono fonts) keep their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
Service icons come from [dashboard-icons](https://github.com/homarr-labs/dashboard-icons).
