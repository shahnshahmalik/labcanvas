"""Login: one password, session cookies, standard library only.

Every request needs a session except the page shell, static files and /api/auth/* (see
`is_public`: anything not listed there is protected by default). On a fresh install, or the first
start after upgrading from a version without login, the page asks for a new password.

Guessing is limited three ways, see "slowing down guesses" below. No limit is permanent, none
affects devices that are already signed in, and a device that has signed in before can't be locked
out by guesses made elsewhere.

Forgot the password? `docker exec labcanvas python -m app.auth reset`

LABCANVAS_PASSWORD  sets the password from the environment (it can't be changed in the UI then)
LABCANVAS_AUTH=off  turns login off, for installs behind a proxy that already authenticates
"""

import base64
import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
import sys
import threading
import time
from collections import deque
from contextlib import closing

from . import store
from .store import db

log = logging.getLogger("labcanvas.auth")

COOKIE = "labcanvas_session"
DEVICE_COOKIE = "labcanvas_device"
SESSION_DAYS = 30
DEVICE_DAYS = 365
TOUCH_SECONDS = 3600  # how often an active session's expiry is pushed forward
MIN_PASSWORD, MAX_PASSWORD = 10, 200
# Browsers only let this site's own pages send a custom header, so requiring one on every change
# stops other sites, and other apps on the same machine, from using the cookie (CSRF).
CSRF_HEADER = "x-labcanvas"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

ENABLED = os.environ.get("LABCANVAS_AUTH", "on").strip().lower() not in ("off", "false", "0", "no")
ENV_PASSWORD = os.environ.get("LABCANVAS_PASSWORD") or None

_hash_lock = threading.Lock()  # one hash at a time: each needs 16 MB


class AuthError(Exception):
    def __init__(self, status: int, detail: str, retry_after: int | None = None):
        self.status, self.detail, self.retry_after = status, detail, retry_after


# ---------- password ----------

def _hash(password: str, salt: bytes) -> bytes:
    with _hash_lock:
        return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


def _matches(password: str, stored: dict) -> bool:
    return hmac.compare_digest(_hash(password, base64.b64decode(stored["salt"])), base64.b64decode(stored["hash"]))


def _store_password(c, password: str):
    """Save the password, end every session and forget every known device."""
    salt = secrets.token_bytes(16)
    record = {"salt": base64.b64encode(salt).decode(), "hash": base64.b64encode(_hash(password, salt)).decode()}
    c.execute("DELETE FROM sessions")
    c.execute("DELETE FROM devices")
    store.set_setting(c, "auth", record)  # commits


# Guessers start with these. Compared without case, digits and symbols at the ends, and with common
# letter swaps undone, so "P@ssw0rd2026!" is caught too.
COMMON = {"password", "passwort", "labcanvas", "homelab", "raspberry", "raspberrypi", "administrator", "admin", "changeme",
          "letmein", "welcome", "iloveyou", "qwerty", "qwertyuiop", "qwertz", "qwertzuiop", "asdfghjkl", "dashboard",
          "football", "baseball", "superman", "sunshine", "princess", "dragon", "monkey", "master", "secret", "docker"}
SWAPS = str.maketrans("@430157$!", "aaeolstsi")
RUNS = ("01234567890123456789", "abcdefghijklmnopqrstuvwxyz", "qwertyuiopasdfghjklzxcvbnm")


def _is_common(password: str) -> bool:
    p = password.lower()
    letters = p.strip("0123456789!@#$%^&*()-_=+.,?/ ")
    if not letters:  # only digits and symbols
        return True
    if len(set(p)) < 5 or any(p in run or p in run[::-1] for run in RUNS):
        return True
    for word in (letters, letters.translate(SWAPS), p.translate(SWAPS)):
        half = word[:len(word) // 2]
        if word in COMMON or (half in COMMON and half * 2 == word):
            return True
    return False


def _check_new(password: str):
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise AuthError(400, f"use a password of {MIN_PASSWORD} to {MAX_PASSWORD} characters")
    if _is_common(password):
        raise AuthError(400, "that password is too easy to guess; try a few unrelated words")


def init():
    """At startup: apply LABCANVAS_PASSWORD and drop expired sessions."""
    if not ENABLED:
        return
    with closing(db()) as c:
        if ENV_PASSWORD:
            stored = store.get_setting(c, "auth")
            if not stored or not _matches(ENV_PASSWORD, stored):
                _store_password(c, ENV_PASSWORD)
            if len(ENV_PASSWORD) < MIN_PASSWORD or _is_common(ENV_PASSWORD):
                log.warning("LABCANVAS_PASSWORD is short or common: use at least %d characters", MIN_PASSWORD)
        for table in ("sessions", "devices"):
            c.execute(f"DELETE FROM {table} WHERE expires<?", (time.time(),))
        c.commit()


# ---------- sessions ----------

def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()  # the database never holds a usable token


def _new_token(c, table: str, days: int) -> str:
    token = secrets.token_urlsafe(32)
    c.execute(f"INSERT INTO {table} (token, expires) VALUES (?,?)", (_digest(token), time.time() + days * 86400))
    c.commit()
    return token


def _sign_in(c, device: str | None) -> tuple[str, str]:
    """(session token, device token). The device cookie survives signing out."""
    if not _known_device(c, device):
        device = _new_token(c, "devices", DEVICE_DAYS)
    return _new_token(c, "sessions", SESSION_DAYS), device


def _known_device(c, device: str | None) -> bool:
    return bool(device) and bool(c.execute("SELECT 1 FROM devices WHERE token=? AND expires>?",
                                           (_digest(device), time.time())).fetchone())


def valid_session(token: str | None) -> bool:
    if not token:
        return False
    now = time.time()
    with closing(db()) as c:
        r = c.execute("SELECT expires FROM sessions WHERE token=?", (_digest(token),)).fetchone()
        if not r or r["expires"] < now:
            return False
        if r["expires"] < now + SESSION_DAYS * 86400 - TOUCH_SECONDS:
            c.execute("UPDATE sessions SET expires=? WHERE token=?", (now + SESSION_DAYS * 86400, _digest(token)))
            c.commit()
    return True


def status(token: str | None) -> dict:
    if not ENABLED:
        return {"enabled": False, "setup_needed": False, "logged_in": True, "managed": False}
    with closing(db()) as c:
        has_password = bool(store.get_setting(c, "auth"))
    return {"enabled": True, "setup_needed": not has_password, "logged_in": valid_session(token),
            "managed": bool(ENV_PASSWORD)}


# ---------- slowing down guesses ----------
#
# 1. Per address: 5 tries, then a wait that doubles from 2 seconds up to 15 minutes.
# 2. All unknown devices together: 100 wrong passwords per hour, however many addresses they come
#    from. This also holds behind a reverse proxy, where every visitor can have the same address or
#    forge one. 100 an hour is under a million a year, which gets nowhere with a password that
#    passes _check_new().
# 3. A device that has signed in before (it keeps a random cookie) has its own limit like (1)
#    instead, so an attack that uses up (2) doesn't lock out the owner.
#
# An attempt counts as wrong until it turns out right. Counting afterwards would let hundreds of
# guesses sent at the same moment through before the first one is counted.

FREE_ATTEMPTS, MAX_WAIT = 5, 900
FORGET_AFTER = 86400  # an address starts over a day after its last wrong password
WINDOW, WINDOW_MAX = 3600, 100

_lock = threading.Lock()
_failures: dict[str, tuple[int, float]] = {}  # address or device -> (wrong in a row, time of the last)
_recent: deque[float] = deque()  # times of wrong passwords from unknown devices


def _address_key(address: str) -> str:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((ip, 64), strict=False))  # one connection owns a whole /64
    return str(ip)


def _too_many(seconds: float):
    wait = int(seconds) + 1
    text = f"{wait} seconds" if wait < 120 else f"{wait // 60 + 1} minutes"
    raise AuthError(429, f"too many wrong passwords; try again in {text}", retry_after=wait)


def _claim_attempt(key: str, known: bool) -> float:
    """Refuse, or count the attempt as wrong for now. Returns its time, for _forgive()."""
    now = time.time()
    with _lock:
        for k in [k for k, (_, last) in _failures.items() if now - last > FORGET_AFTER]:
            del _failures[k]
        while _recent and now - _recent[0] >= WINDOW:
            _recent.popleft()
        n, last = _failures.get(key, (0, 0.0))
        if n >= FREE_ATTEMPTS:
            wait = last + min(MAX_WAIT, 2 ** (n - FREE_ATTEMPTS + 1)) - now
            if wait > 0:
                _too_many(wait)
        if not known:
            if len(_recent) >= WINDOW_MAX:
                _too_many(_recent[0] + WINDOW - now)
            _recent.append(now)
        _failures[key] = (n + 1, now)
    return now


def _forgive(key: str, known: bool, when: float):
    with _lock:
        _failures.pop(key, None)
        if not known and when in _recent:
            _recent.remove(when)


def _verify(c, password: str, address: str, device: str | None):
    stored = store.get_setting(c, "auth")
    if not stored:
        raise AuthError(409, "no password has been set yet")
    known = _known_device(c, device)
    key = f"device {_digest(device)}" if known else _address_key(address)
    when = _claim_attempt(key, known)
    if len(password) > MAX_PASSWORD or not _matches(password, stored):
        log.warning("wrong password from %s%s", address, " (known device)" if known else "")
        raise AuthError(403, "wrong password")
    _forgive(key, known, when)


# ---------- operations (each returns a session token and a device token) ----------

_setup_lock = threading.Lock()


def setup(password: str) -> tuple[str, str]:
    _check_new(password)
    with _setup_lock, closing(db()) as c:  # two visitors at once: only the first one sets it
        if store.get_setting(c, "auth"):
            raise AuthError(409, "a password is already set; sign in instead")
        _store_password(c, password)
        return _sign_in(c, None)


def login(password: str, address: str, device: str | None) -> tuple[str, str]:
    with closing(db()) as c:
        _verify(c, password, address, device)
        return _sign_in(c, device)


def change_password(current: str, new: str, address: str, session: str | None, device: str | None) -> tuple[str, str]:
    """Also signs out every other device."""
    if not valid_session(session):
        raise AuthError(401, "sign in first")
    if ENV_PASSWORD:
        raise AuthError(400, "the password is set by LABCANVAS_PASSWORD; change it there")
    _check_new(new)
    with closing(db()) as c:
        _verify(c, current, address, device)
        _store_password(c, new)
        return _sign_in(c, None)


def logout(token: str | None):
    if token:
        with closing(db()) as c:
            c.execute("DELETE FROM sessions WHERE token=?", (_digest(token),))
            c.commit()


def is_public(path: str, static_names: set[str]) -> bool:
    """The page shell, its static files and the login endpoints. Everything else needs a session."""
    first = path.lstrip("/").split("/", 1)[0]
    return path == "/" or path.startswith(("/edit/", "/api/auth/")) or first in static_names


def reset():
    with closing(db()) as c:
        c.execute("DELETE FROM settings WHERE key='auth'")
        c.execute("DELETE FROM sessions")
        c.execute("DELETE FROM devices")
        c.commit()


if __name__ == "__main__":
    if sys.argv[1:] != ["reset"]:
        sys.exit("usage: python -m app.auth reset")
    store.migrate()
    reset()
    print("Password removed and every device signed out. Open LabCanvas now to set a new one.")
