"""Optional per-account Muse VM wake. Only the Gadget SDK handles chat."""
from __future__ import annotations

import asyncio
import http.client
import json
import logging
import os
from pathlib import Path
import time

log = logging.getLogger("tg_muse_gateway")


class WakeError(Exception):
    """Only fixed diagnostic codes may be logged."""


class TemporaryFailure(Exception):
    """Service unavailable during a cold start."""


def _cookie(path: str) -> str:
    with Path(path).open("r", encoding="ascii") as source:
        if os.name == "posix" and os.fstat(source.fileno()).st_mode & 0o077:
            raise WakeError("cookie_permissions")
        value = source.read(16385).strip()
    if len(value) > 16384 or "=" not in value or not value.isprintable():
        raise WakeError("invalid_cookie")
    return value


def _request(cookie: str, payload: dict | None = None) -> dict:
    # Fixed host and no redirects, even when an expired login returns a 302.
    conn = http.client.HTTPSConnection("muse.ai", timeout=5)
    headers = {"Cookie": cookie, "Accept": "application/json", "X-App-Id": "hatch-web"}
    try:
        if payload is None:
            conn.request("GET", "/api/session?vm_state=live", headers=headers)
        else:
            headers.update({"Content-Type": "application/json", "Origin": "https://muse.ai"})
            conn.request("POST", "/api/hatch/vm/wake", json.dumps(payload), headers)
        with conn.getresponse() as response:
            if response.status in (502, 503, 504):
                raise TemporaryFailure
            if not 200 <= response.status < 300:
                raise WakeError(f"http_{response.status}")
            if payload is not None:
                return {}
            body = response.read(1048577)
            if len(body) > 1048576:
                raise WakeError("oversized_session")
            info = json.loads(body)
            if not isinstance(info, dict):
                raise WakeError("invalid_session")
            return info
    finally:
        conn.close()


async def wake_vm(account: str, cookie_file: str) -> None:
    """Called only after SDK grace expires. The caller owns the deadline."""
    try:
        cookie = await asyncio.to_thread(_cookie, cookie_file)
        vm = None
        retry = 0
        next_post = 0.0
        while True:
            try:
                info = await asyncio.to_thread(_request, cookie)
            except (TemporaryFailure, ConnectionError, TimeoutError):
                await asyncio.sleep(5)
                continue
            state = info.get("vm_state")
            if not isinstance(state, str) or not state.strip():
                return
            state = state.upper()
            if state == "DISABLED":
                raise WakeError("disabled")
            if state in ("RUNNING", "LIVE", "READY"):
                log.info("[%s] VM running, waiting for Gadget SDK", account)
                return
            current = info.get("vm_id") or info.get("vmId")
            if not isinstance(current, str) or not current.strip() or (vm and current != vm):
                raise WakeError("invalid_or_changed_vm")
            vm = current
            # UNKNOWN gets one fallback after the SDK has already tried connecting.
            if state == "UNKNOWN" and retry:
                return
            if time.monotonic() >= next_post:
                try:
                    await asyncio.to_thread(_request, cookie, {"vm_id": vm, "retry_count": retry})
                except (TemporaryFailure, ConnectionError, TimeoutError):
                    log.warning("[%s] Web Wake unconfirmed, rechecking session", account)
                else:
                    log.info("[%s] Web Wake submitted (retry_count=%d)", account, retry)
                retry += 1
                next_post = time.monotonic() + 10
            await asyncio.sleep(2)
    except WakeError as exc:
        log.warning("[%s] Web Wake stopped (%s), SDK still probing", account, exc)
    except Exception as exc:
        # HTTP and decoding errors can contain secrets. Never log their messages.
        log.warning("[%s] Web Wake failed (%s), SDK still probing", account, type(exc).__name__)
