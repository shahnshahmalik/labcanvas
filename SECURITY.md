# Security

## Supported versions

Only the latest release receives security fixes.

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Use GitHub's
[private vulnerability reporting](https://github.com/shahnshahmalik/labcanvas/security/advisories/new)
instead. You can expect an acknowledgement within a week.

Especially welcome: ways for a widget to escape its sandbox, read another widget's data, reach
hosts or secrets it wasn't granted, or obtain the AI provider key.

## Deployment notes

- **Update to 1.0.0 or later.** Up to 0.4.0, headers with secrets could follow a redirect to another allowed port of
  the same host, or from https to http.
- **Never run a version before 0.4.0.** Those have no login: anyone who can reach them can change
  the dashboard, read widget data and spend the configured AI key.
- The first visitor of a new install, or of one just upgraded to 0.4.0, chooses the password. Open it
  right away or set `LABCANVAS_PASSWORD`.
- The password is stored as a salted scrypt hash, and session and device tokens only as hashes.
- Wrong passwords are limited per address (IPv6: per /64) and for all unknown devices together. The
  second limit is what counts behind a reverse proxy, where addresses can be shared or forged. The
  counters are in memory and start over when LabCanvas restarts.
- Each wrong password is logged as `wrong password from <address>`, for tools such as fail2ban.
- Cookies are shared by all ports of a host name. If you run apps you don't trust on the same
  machine, give LabCanvas its own host name.
- `LABCANVAS_AUTH=off` removes the login. Use it only behind a proxy that authenticates, and make
  sure LabCanvas can't be reached around that proxy.
- Secrets and AI keys are stored unencrypted in the SQLite database (`/data` in Docker). Protect
  that volume like any credential store.
- The optional helper has the Docker socket, which is as powerful as root. Its code only lists
  containers and reads logs, and `compose.yaml` runs it without a network, extra privileges or a writable
  file system. If you don't use containers or cleanup, leave it out.
- With `LABCANVAS_CLEANUP=on`, the helper can also delete build cache, unused images and rotated logs. The
  rules in `app/cleanup.py` are checked in the helper right before deleting, whatever LabCanvas asks for.
- Scripts run in the optional script runner, a container without a network, Docker socket, writable files or
  access to the database. Each script is a single process with its own user and hard kernel limits for
  memory, files and processes; `tests/check_runner.py` tries to get around them on every change. LabCanvas fills in
  secrets, so a script never sees them, unless an allowed host sends them back. Scripts share the kernel with
  your server, like every container: read the code before you turn one on.
- Plugins are other people's code, and LabCanvas can't tell a good one from a bad one. It limits what they
  can do: installing one grants and starts nothing, permissions and tasks are approved separately, and updates never
  happen on their own. The assistant can't install plugins. A malicious theme can't run code, but it can make
  text hard to read.
- A task runs only after you turn it on, and only in the version you
  saw. A task that calls a URL can reach only the host in that URL, and only use the secrets it names.
- Removed widgets keep their stored data while the undo history can bring them back. *Clear history*
  deletes it.
- The widget sandbox and its known limits are documented in
  [WIDGETS.md](WIDGETS.md#security-model).
