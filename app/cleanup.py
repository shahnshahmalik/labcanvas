"""Cleanup for the helper: finds what can go, and deletes only that.

Off unless LABCANVAS_CLEANUP=on. Exactly three things can be cleaned, each only after a number of days:

  build-cache  Docker's build cache that hasn't been used since
  images       Docker images from before then that no container uses, running or stopped
  logs         rotated log files and archived journals from before then, below LOGS (the host's /var/log)

The rules live here, next to the Docker socket, so LabCanvas can't ask for more. `clean()` works out
the list again and deletes only what is on it now *and* was in the preview it was given. There is
no code for volumes, containers or networks.
"""

import json
import math
import os
import re
import stat
import threading
import time
from datetime import datetime
from urllib.parse import quote

from . import docker_socket
from .docker_socket import HelperError

ENABLED = os.environ.get("LABCANVAS_CLEANUP", "off").strip().lower() in ("on", "1", "true", "yes")
LOGS = os.environ.get("LABCANVAS_LOGS", "/host/log")
TARGETS = ("images", "build-cache", "logs")  # in this order: removing an image can free build cache
MIN_DAYS, MAX_DAYS = 1, 3650
DAY = 86400
SLOW = 900  # Docker can take minutes to delete gigabytes

# Tags people give to images they want to go back to, e.g. app:rollback-1.2 or app:pre-3f2a1c.
PROTECTED = re.compile(r"(^|[-_.])(rollback|pre|previous|prev|backup|bak|keep|old|stable|saved?)([-_.\d]|$)", re.I)
ROTATED = re.compile(r"([-.]\d{8}(-\d+)?|\.(gz|xz|bz2|zst))$")
NUMBERED = re.compile(r"\.\d{1,4}$")
JOURNAL = re.compile(r"(@.+\.journal|\.journal~)$")

_lock = threading.Lock()


def _json(path: str, timeout: float = 60):
    return json.loads(docker_socket.request(path, timeout=timeout)[0])


def _time(text: str | None) -> float:
    """Docker's times, e.g. 2026-01-02T03:04:05.123456789Z. Year 1 means never."""
    if not text or text.startswith("0001"):
        return 0.0
    text = re.sub(r"\.\d+", "", text)
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()  # unknown format: treat it as new, so it is kept


# ---------- what can go ----------

def _tags(image: dict) -> list[str]:
    return [t for t in image.get("RepoTags") or [] if t != "<none>:<none>"]


def _why_kept(image: dict, before: float) -> str | None:
    """The reason to keep an image that no container uses, or None."""
    tags = _tags(image)
    if any(PROTECTED.search(t.rsplit(":", 1)[-1]) for t in tags):
        return "its tag looks like a version you saved to go back to"
    info = _json(f"/images/{quote(image['Id'], safe=':')}/json")
    if tags:
        identity = info.get("Identity") or {}
        if identity:  # Docker 29+ knows where an image came from
            downloaded = bool(identity.get("Pull")) and not identity.get("Build")
        else:  # the classic image store only has a digest for images from a registry
            downloaded = "Descriptor" not in image and bool(image.get("RepoDigests"))
        if not downloaded:
            return "it may have been built on this machine, so it can't be downloaded again"
    if max(float(image.get("Created") or 0), _time((info.get("Metadata") or {}).get("LastTagTime"))) > before:
        return "it is too new"
    return None


def _images(before: float):
    containers = _json("/containers/json?all=1")
    used = {c.get("ImageID") for c in containers} | {c.get("Image") for c in containers}
    items, kept = [], []
    for image in _json("/images/json"):
        tags = _tags(image)
        if image["Id"] in used or used & set(tags):
            continue
        entry = {"target": "images", "label": ", ".join(tags) or f"untagged image {image['Id'].split(':')[-1][:12]}",
                 "size": image.get("Size") or 0}
        reason = _why_kept(image, before)
        if reason:
            kept.append({**entry, "reason": reason})
        else:
            items.append({**entry, "id": "image " + image["Id"], "tags": tags})
    return items, kept


def _build_cache(before: float):
    usage = _json("/system/df?type=build-cache&verbose=true", timeout=SLOW)
    records = (usage.get("BuildCacheUsage") or {}).get("Items") or usage.get("BuildCache") or []
    old = [r for r in records if not r.get("InUse") and _time(r.get("LastUsedAt")) <= before]
    if not old:
        return [], []
    # Shared records are also part of an image, so deleting them frees nothing.
    size = sum(r.get("Size") or 0 for r in old if not r.get("Shared"))
    return [{"target": "build-cache", "id": "build-cache", "label": f"Docker build cache ({len(old)} entries)", "size": size}], []


def _is_old_log(name: str, folder: set[str]) -> bool:
    """syslog.1 only counts next to a syslog: Samba's log.192.168.1.20 is a log in use."""
    if m := NUMBERED.search(name):
        return name[:m.start()] in folder
    return bool(ROTATED.search(name) or JOURNAL.search(name))


def _log_files(before: float):
    """Yields (path below LOGS, size, open directory, name). Never follows a link."""
    for folder, _, files, fd in os.fwalk(LOGS, follow_symlinks=False):
        if not os.access(".", os.W_OK, dir_fd=fd):
            continue
        names = set(files)
        for name in files:
            if not _is_old_log(name, names):
                continue
            try:
                s = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(s.st_mode) and s.st_mtime <= before:
                yield os.path.relpath(os.path.join(folder, name), LOGS), s.st_blocks * 512, fd, name


def _logs(before: float):
    if not os.path.isdir(LOGS):
        raise HelperError(503, "the helper can't see the log folder; see “Cleanup” in the LabCanvas README")
    return [{"target": "logs", "id": "log " + path, "label": path, "size": size}
            for path, size, _, _ in sorted(_log_files(before))], []


FINDERS = {"images": _images, "build-cache": _build_cache, "logs": _logs}


def status() -> dict:
    return {"cleanup": ENABLED, "logs": ENABLED and os.path.isdir(LOGS)}


def _require_enabled():
    if not ENABLED:
        raise HelperError(403, "Cleanup is turned off in the helper. See “Cleanup” in the LabCanvas README.")


def preview(days: dict) -> dict:
    """`days`: {target: only what is at least this many days old}. Deletes nothing."""
    _require_enabled()
    if not days or not isinstance(days, dict):
        raise HelperError(400, "choose what to clean up")
    now, before, items, kept = time.time(), {}, [], []
    for target, n in days.items():
        if target not in FINDERS or type(n) is not int or not MIN_DAYS <= n <= MAX_DAYS:
            raise HelperError(400, f"cleanup needs {', '.join(TARGETS)} with {MIN_DAYS} to {MAX_DAYS} days")
        before[target] = now - n * DAY
    for target in TARGETS:
        if target in before:
            found, saved = FINDERS[target](before[target])
            items += found
            kept += saved
    return {"before": before, "items": items, "kept": kept, "size": sum(i["size"] for i in items)}


# ---------- deleting ----------

def _clean_images(items: list[dict]):
    for item in items:
        # By tag, never with force: Docker itself then refuses images that are in use.
        for name in item["tags"] or [item["id"].split(" ", 1)[1]]:
            docker_socket.request(f"/images/{quote(name, safe='/:@')}", method="DELETE", timeout=SLOW)
        yield item, item["size"]


def _clean_build_cache(items: list[dict], before: float):
    for item in items:
        unused_for = math.ceil(time.time() - before) + 1
        filters = quote(json.dumps({"until": [f"{unused_for}s"]}))
        body, _ = docker_socket.request(f"/build/prune?all=true&filters={filters}", method="POST", timeout=SLOW)
        yield item, json.loads(body).get("SpaceReclaimed") or 0


def _clean_logs(wanted: set[str], before: float, failed: list[dict]):
    for path, size, fd, name in _log_files(before):
        if "log " + path in wanted:
            try:
                os.unlink(name, dir_fd=fd)
            except OSError as e:
                failed.append({"target": "logs", "detail": f"{path}: {e.strerror}"})
                continue
            yield {"target": "logs", "label": path}, size


def clean(before: dict, ids: list) -> dict:
    """Delete the items of a preview, as far as they still qualify."""
    _require_enabled()
    if not isinstance(before, dict) or not isinstance(ids, list):
        raise HelperError(400, "invalid cleanup request")
    newest = time.time() - MIN_DAYS * DAY + 1
    for target, t in before.items():
        if target not in FINDERS or type(t) not in (int, float) or not 0 <= t <= newest:
            raise HelperError(400, "invalid cleanup request")
    if not _lock.acquire(blocking=False):
        raise HelperError(409, "a cleanup is already running")
    wanted = {i for i in ids if isinstance(i, str)}
    done, failed = [], []
    try:
        for target in TARGETS:
            if target not in before:
                continue
            if target == "logs":
                steps = [lambda: _clean_logs(wanted, before["logs"], failed)]
            else:
                items = [i for i in FINDERS[target](before[target])[0] if i["id"] in wanted]
                run = _clean_images if target == "images" else lambda x: _clean_build_cache(x, before["build-cache"])
                steps = [lambda i=i, run=run: run([i]) for i in items]
            for step in steps:  # one failure doesn't stop the rest
                try:
                    done += [{"target": i["target"], "label": i["label"], "size": size} for i, size in step()]
                except (HelperError, OSError) as e:
                    failed.append({"target": target, "detail": getattr(e, "detail", type(e).__name__)})
    finally:
        _lock.release()
    return {"done": done, "failed": failed, "size": sum(i["size"] for i in done)}
