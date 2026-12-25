"""Talks to the optional helper (app/helper.py) that can see containers and their logs."""

import asyncio
import os
import time

import httpx

SOCKET = os.environ.get("LABCANVAS_HELPER", "/run/labcanvas/helper.sock")
CACHE_SECONDS = 2.0  # several container widgets share one lookup

_cache = {"t": 0.0, "data": None}
_lock = asyncio.Lock()


class HelperError(Exception):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail


def available() -> bool:
    return os.path.exists(SOCKET)


async def _get(path: str, params: dict | None = None):
    if not available():
        raise HelperError(503, "The helper isn't running. See “Containers and logs” in the LabCanvas README.")
    try:
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=SOCKET), timeout=10.0) as client:
            r = await client.get(f"http://helper{path}", params=params)
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise HelperError(503, f"The helper isn't answering ({type(e).__name__}).")
    if r.status_code >= 400:
        raise HelperError(r.status_code, data.get("detail", "helper error"))
    return data


async def containers() -> list[dict]:
    async with _lock:
        if _cache["data"] is None or time.monotonic() - _cache["t"] >= CACHE_SECONDS:
            _cache.update(data=await _get("/containers"), t=time.monotonic())
        return _cache["data"]


async def logs(container: str, tail: int, since: int) -> dict:
    return await _get("/logs", {"container": container, "tail": tail, "since": since})
