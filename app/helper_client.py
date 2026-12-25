"""Talks to the optional helper (app/helper.py) that can see containers and their logs, and clean up."""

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


async def _ask(path: str, params: dict | None = None, body: dict | None = None, timeout: float = 10.0):
    if not available():
        raise HelperError(503, "The helper isn't running. See “Containers and logs” in the LabCanvas README.")
    try:
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=SOCKET), timeout=timeout) as client:
            r = await client.request("GET" if body is None else "POST", f"http://helper{path}", params=params, json=body)
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise HelperError(503, f"The helper isn't answering ({type(e).__name__}).")
    if r.status_code >= 400:
        raise HelperError(r.status_code, data.get("detail", "helper error"))
    return data


async def containers() -> list[dict]:
    async with _lock:
        if _cache["data"] is None or time.monotonic() - _cache["t"] >= CACHE_SECONDS:
            _cache.update(data=await _ask("/containers"), t=time.monotonic())
        return _cache["data"]


async def logs(container: str, tail: int, since: int) -> dict:
    return await _ask("/logs", {"container": container, "tail": tail, "since": since})


async def cleanup_status() -> dict:
    """{"state": "ready" | "off" | "no-helper", "logs": can it see the log folder?}"""
    if not available():
        return {"state": "no-helper", "logs": False}
    try:
        s = await _ask("/cleanup")
    except HelperError:
        return {"state": "no-helper", "logs": False}
    return {"state": "ready" if s.get("cleanup") else "off", "logs": bool(s.get("logs"))}


async def cleanup_preview(days: dict) -> dict:
    return await _ask("/cleanup/preview", body={"days": days}, timeout=300)


async def cleanup_run(before: dict, ids: list[str]) -> dict:
    return await _ask("/cleanup/run", body={"before": before, "ids": ids}, timeout=3600)
