"""Isolated unprivileged Muse Web Noise control worker (Phase 3).

Runs strictly as the per-account unprivileged user ``muse-wake-<account>`` with
``0700`` home and ``.session.lock`` exclusion (same security model as
``muse_profile.py``). Cookies and short-lived gateway tokens stay strictly in
this process's memory and are NEVER written to disk or printed to stdout/stderr.

Supported narrow operations (all verify ``sha256(vm_id) == expected_sha256``):
  - ``list-approvals <expected_sha256>``
      Calls ``sentinel GET /approvals`` and emits strictly allowlisted JSON.
  - ``decide-approval <expected_sha256> <approval_id> <allow_once|deny_once>``
      Calls ``sentinel POST /approvals/{approval_id}/decide`` with single-use
      decisions only and returns a normalized outcome.
  - ``capture-browser <expected_sha256> [--task-id ID] [--action-id ID]``
      Reads ``daemon GET /api/computer/context`` and fetches an official binary
      screenshot from ``/api/browser-activity/actions/{id}/snapshot`` or
      ``/api/computer/previews/{task_id}/{sha256}``. Never wakes a sleeping VM
      and never substitutes a local Chrome page.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import fcntl
import hashlib
import json
import os
import re
import signal
import sys
import urllib.parse
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

# Ensure sibling gateway modules are importable when launched with -E -s
_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from muse_artifacts import DEFAULT_MAX_ARTIFACT_BYTES, ArtifactError, inspect_image_bytes
from muse_delivery import validate_workspace_sandbox_path
from muse_native_approvals import (
    ALLOWED_NATIVE_DECISIONS,
    parse_approval_item,
    parse_approvals_snapshot,
)

NOISE_HOST = "hatch.metaaivm.com"
DEFAULT_MAX_WORKSPACE_FILE_BYTES = 20 * 1024 * 1024
HARD_MAX_WORKSPACE_FILE_BYTES = 50 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SLEEPING_STATES = frozenset({"OFF", "STOPPED", "SUSPENDED", "DISABLED"})

_FETCH_SESSION_ONLY_JS = """async () => {
    const headers = {"x-app-id": "hatch-web", "accept": "application/json"};
    const sr = await fetch("/api/session?vm_state=live", {
        headers, credentials: "same-origin", redirect: "manual",
        cache: "no-store", signal: AbortSignal.timeout(8000),
    });
    if (!sr.ok) return {status: sr.status, stage: "session"};
    const s = await sr.json();
    const vmId = s.vm_id || s.vmId || "";
    const vmName = s.vm_name || s.vmName || "";
    const vmState = String(s.vm_state || "").toUpperCase();
    const endpointUrl = s.endpoint_url || "";
    return {status: 200, vm_id: vmId, vm_name: vmName, vm_state: vmState, endpoint_url: endpointUrl};
}"""

_FETCH_HATCH_TOKEN_JS = """async (params) => {
    const tr = await fetch("/api/hatch/token", {
        method: "POST",
        headers: {"content-type": "application/json", "x-app-id": "hatch-web"},
        credentials: "same-origin", redirect: "manual",
        body: JSON.stringify({vmAddress: params.endpointUrl || "", vmName: params.vmName || ""}),
        signal: AbortSignal.timeout(8000),
    });
    if (!tr.ok) return {token_status: tr.status, token: ""};
    const td = await tr.json().catch(() => ({}));
    return {token_status: 200, token: td.token || ""};
}"""


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def _validate_safe_path_id(raw: str, name: str) -> str:
    value = str(raw or "").strip()
    if not _SAFE_ID_RE.fullmatch(value) or ".." in value or "/" in value or "\\" in value:
        raise ValueError(f"invalid {name}")
    return value


def extract_preview_candidates(context_result: Any) -> list[dict[str, str]]:
    """Extract allowlisted official preview/snapshot paths from ``/api/computer/context``.

    Only returns paths matching:
      - ``/fs/raw/workspace/.hatch-browser/<safe_image_filename>`` (mapped from
        ``sandbox://workspace/.hatch-browser/<safe_image_filename>``)
      - ``/api/browser-activity/actions/<id>/snapshot``
      - ``/api/computer/previews/<task_id>/<sha256>``
    """
    if not isinstance(context_result, dict):
        return []
    candidates: list[dict[str, str]] = []
    seen: set[str] = set()

    def _consider(
        path: str,
        *,
        task_id: str = "",
        task_session_id: str = "",
        artifact_id: str = "",
        kind: str = "browser_screenshot",
        expected_sha256: str = "",
        page_title: str = "",
        domain: str = "",
        task_status: str = "",
        control_owner: str = "",
        step_count: int = 0,
        updated_at_ms: int = 0,
    ) -> None:
        if not isinstance(path, str):
            return
        clean = path.strip().split("?", 1)[0]
        if clean.startswith("sandbox://workspace/.hatch-browser/"):
            fname = clean[len("sandbox://workspace/.hatch-browser/") :]
            if re.fullmatch(r"[A-Za-z0-9._-]{1,220}\.(?:jpg|jpeg|png|webp)", fname, re.I) and ".." not in fname:
                mapped = f"/fs/raw/workspace/.hatch-browser/{fname}"
                if mapped not in seen:
                    seen.add(mapped)
                    candidates.append(
                        {
                            "path": mapped,
                            "task_id": task_id,
                            "task_session_id": task_session_id,
                            "artifact_id": artifact_id or fname.rsplit(".", 1)[0][:64],
                            "kind": kind,
                            "expected_sha256": expected_sha256,
                            "page_title": page_title,
                            "domain": domain,
                            "task_status": task_status,
                            "control_owner": control_owner,
                            "step_count": step_count,
                            "updated_at_ms": updated_at_ms,
                        }
                    )
            return
        if clean in seen or ".." in clean:
            return
        if re.fullmatch(r"/api/browser-activity/actions/[A-Za-z0-9][A-Za-z0-9._:-]{0,127}/snapshot", clean):
            seen.add(clean)
            candidates.append(
                {
                    "path": clean,
                    "task_id": task_id,
                    "task_session_id": task_session_id,
                    "artifact_id": artifact_id or clean.split("/")[-2],
                    "kind": kind,
                    "expected_sha256": expected_sha256,
                    "page_title": page_title,
                    "domain": domain,
                    "task_status": task_status,
                    "control_owner": control_owner,
                    "step_count": step_count,
                    "updated_at_ms": updated_at_ms,
                }
            )
        elif re.fullmatch(r"/api/computer/previews/[A-Za-z0-9][A-Za-z0-9._:-]{0,127}/[0-9a-fA-F]{16,128}", clean):
            seen.add(clean)
            parts = clean.split("/")
            candidates.append(
                {
                    "path": clean,
                    "task_id": task_id or parts[-2],
                    "task_session_id": task_session_id,
                    "artifact_id": artifact_id or parts[-1][:32],
                    "kind": kind,
                    "expected_sha256": expected_sha256,
                    "page_title": page_title,
                    "domain": domain,
                    "task_status": task_status,
                    "control_owner": control_owner,
                    "step_count": step_count,
                    "updated_at_ms": updated_at_ms,
                }
            )

    for list_key in ("tasks", "computer_control_tasks", "browser_tasks"):
        items = context_result.get(list_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("browser_task_id") or item.get("task_id") or item.get("id") or "").strip()
            tsid = str(item.get("session_id") or "").strip()[:128]
            site = item.get("current_site") if isinstance(item.get("current_site"), dict) else {}
            domain = str(site.get("domain") or "").strip()[:120]
            page_title = str(site.get("page_title") or "").strip()[:120]
            task_status = str(item.get("display_status") or item.get("status") or "").strip()[:64]
            control_owner = str(item.get("control_owner") or "").strip()[:64]
            try:
                step_count = int(item.get("step_count") or 0)
            except (TypeError, ValueError):
                step_count = 0
            try:
                updated_at_ms = int(item.get("updated_at_ms") or 0)
            except (TypeError, ValueError):
                updated_at_ms = 0
            meta_kw = dict(
                task_id=tid,
                task_session_id=tsid,
                page_title=page_title,
                domain=domain,
                task_status=task_status,
                control_owner=control_owner,
                step_count=step_count,
                updated_at_ms=updated_at_ms,
            )

            # Highest priority: official latest_screenshot object from /api/computer/context
            latest_shot = item.get("latest_screenshot")
            if isinstance(latest_shot, dict):
                shot_url = latest_shot.get("url")
                shot_sha = str(latest_shot.get("sha256") or "").strip().lower()
                shot_aid = str(latest_shot.get("action_id") or "").strip()
                if isinstance(shot_url, str):
                    _consider(
                        shot_url,
                        artifact_id=shot_aid,
                        kind="browser_latest_screenshot",
                        expected_sha256=shot_sha,
                        **meta_kw,
                    )

            for key in ("preview_url", "snapshot_url", "screenshot_url", "url"):
                val = item.get(key)
                if isinstance(val, str):
                    _consider(val, **meta_kw)
            sha = str(item.get("preview_sha256") or item.get("sha256") or "").strip()
            if tid and sha and re.fullmatch(r"[0-9a-fA-F]{16,128}", sha):
                _consider(
                    f"/api/computer/previews/{tid}/{sha}",
                    artifact_id=sha[:32],
                    expected_sha256=sha.lower(),
                    **meta_kw,
                )
            aid = str(item.get("latest_action_id") or item.get("action_id") or "").strip()
            if aid and _SAFE_ID_RE.fullmatch(aid):
                _consider(
                    f"/api/browser-activity/actions/{aid}/snapshot",
                    artifact_id=aid,
                    **meta_kw,
                )

    return candidates


_MAIN_SESSION_SENTINELS = frozenset({"", "default", "__main__"})


def _session_matches(task_session_id: str, caller_session_id: str) -> bool:
    """Return True when a candidate's task_session_id is permitted for caller_session_id."""
    if caller_session_id in _MAIN_SESSION_SENTINELS:
        return task_session_id in _MAIN_SESSION_SENTINELS
    return bool(task_session_id) and task_session_id == caller_session_id


def _candidate_in_scope(
    candidate: dict[str, Any],
    *,
    session_id: str | None,
    allow_default_fallback: bool,
    has_tagged_sessions: bool,
) -> bool:
    if session_id is None:
        return True
    tsid = str(candidate.get("task_session_id") or "").strip()
    if _session_matches(tsid, session_id):
        return True
    if allow_default_fallback and tsid == "default":
        return True
    if not tsid and not has_tagged_sessions:
        return True
    return False


def select_preview_candidates(
    candidates: list[dict[str, str]],
    *,
    task_id: str | None = None,
    session_id: str | None = None,
    allow_default_fallback: bool = False,
) -> tuple[list[dict[str, str]], str | None, list[str]]:
    """Strictly select preview candidates without silently falling back across tasks or sessions.

    When ``allow_default_fallback=True`` (explicitly opted in for owner-only 1-on-1
    DMs), a side-chat caller whose UUID has no direct match may match Muse's
    VM-wide ``"default"`` browser pool (since Muse currently tags VM browser tasks
    with ``session_id="default"``), while still refusing to cross between distinct
    side-chat UUIDs.
    """
    has_tagged_sessions = any(
        bool(str(c.get("task_session_id") or "").strip()) for c in candidates
    )
    scoped_candidates = [
        c
        for c in candidates
        if _candidate_in_scope(
            c,
            session_id=session_id,
            allow_default_fallback=allow_default_fallback,
            has_tagged_sessions=has_tagged_sessions,
        )
    ]
    scoped_available_tasks = list(
        dict.fromkeys(
            str(c.get("task_id") or "") for c in scoped_candidates if c.get("task_id")
        )
    )
    if task_id:
        matched = [c for c in candidates if c.get("task_id") == task_id]
        if not matched:
            return [], "task_not_found", scoped_available_tasks
        if session_id is not None:
            scoped = [
                c
                for c in matched
                if _candidate_in_scope(
                    c,
                    session_id=session_id,
                    allow_default_fallback=allow_default_fallback,
                    has_tagged_sessions=has_tagged_sessions,
                )
            ]
            if not scoped:
                return [], "session_task_not_found", scoped_available_tasks
            return scoped, None, [task_id]
        return matched, None, [task_id]

    if not candidates:
        return [], "no_active_browser_task", []

    filtered = candidates
    if session_id is not None:
        sess_matched = [
            c
            for c in candidates
            if _session_matches(str(c.get("task_session_id") or "").strip(), session_id)
        ]
        if sess_matched:
            filtered = sess_matched
        else:
            default_pool = (
                [
                    c
                    for c in candidates
                    if str(c.get("task_session_id") or "").strip() == "default"
                ]
                if allow_default_fallback
                else []
            )
            if default_pool:
                filtered = default_pool
            else:
                # Never silently fall back across sessions (neither side->side nor main->side).
                other_sessions = {
                    str(c.get("task_session_id") or "").strip()
                    for c in candidates
                    if str(c.get("task_session_id") or "").strip()
                }
                if other_sessions:
                    return [], "session_task_not_found", scoped_available_tasks

    distinct_tasks = list(
        dict.fromkeys(str(c.get("task_id") or "") for c in filtered if c.get("task_id"))
    )
    if len(distinct_tasks) > 1:
        return [], "ambiguous_browser_tasks", distinct_tasks
    return filtered, None, distinct_tasks


def classify_decide_response(
    *,
    approval_id: str,
    decision: str,
    http_status: int,
    body: Any,
) -> dict[str, Any]:
    """Strictly require an explicit server terminal confirmation matching ``decision``.

    HTTP 200 without a matching ``approval`` object or without an explicit
    terminal status in the expected direction is classified as ``unknown``.
    """
    if http_status == 410:
        return {"ok": False, "outcome": "expired", "approval_id": approval_id, "http_status": http_status}
    if http_status in (400, 403, 404, 409):
        return {"ok": False, "outcome": "rejected", "approval_id": approval_id, "http_status": http_status}
    if http_status != 200 or not isinstance(body, dict):
        return {"ok": False, "outcome": "unknown", "approval_id": approval_id, "http_status": http_status}

    result = body.get("result") if isinstance(body.get("result"), dict) else body
    approval_obj = result.get("approval") if isinstance(result, dict) and isinstance(result.get("approval"), dict) else None
    if approval_obj is None:
        return {
            "ok": False,
            "outcome": "unknown",
            "approval_id": approval_id,
            "code": "missing_approval_object",
        }
    remote_id = str(approval_obj.get("approval_id") or approval_obj.get("id") or "").strip()
    if remote_id != approval_id:
        return {
            "ok": False,
            "outcome": "unknown",
            "approval_id": approval_id,
            "code": "approval_id_mismatch",
        }
    remote_status = str(approval_obj.get("status") or "").strip().lower()
    if decision == "allow_once" and remote_status in ("approved", "allowed"):
        return {
            "ok": True,
            "outcome": "accepted",
            "approval_id": approval_id,
            "decision": decision,
            "remote_status": remote_status,
        }
    if decision == "deny_once" and remote_status in ("denied", "rejected"):
        return {
            "ok": True,
            "outcome": "accepted",
            "approval_id": approval_id,
            "decision": decision,
            "remote_status": remote_status,
        }
    if remote_status in ("expired", "cancelled", "canceled"):
        return {
            "ok": False,
            "outcome": "expired",
            "approval_id": approval_id,
            "remote_status": remote_status,
        }
    return {
        "ok": False,
        "outcome": "unknown",
        "approval_id": approval_id,
        "remote_status": remote_status,
        "code": "unconfirmed_remote_status",
    }


_TRANSIENT_WEB_HTTP_STATUSES = frozenset((502, 503, 504))
_DEFAULT_WEB_SESSION_RETRY_DELAYS = (1.5,)


async def _fetch_web_session_on_page(
    page: Any,
    expected_sha256: str,
    *,
    need_token: bool = True,
    retry_delays: tuple[float, ...] = _DEFAULT_WEB_SESSION_RETRY_DELAYS,
    max_total_retries: int | None = None,
) -> dict[str, Any]:
    """Fetch session metadata (and optional Hatch token) on an already-open page.

    Shares a single bounded transient retry budget across navigation, session fetch,
    and token fetch (default: at most 1 retry total) so degraded edges are never
    hammered across multiple steps.
    """
    budget = (
        len(retry_delays)
        if max_total_retries is None
        else min(len(retry_delays), max(0, int(max_total_retries)))
    )
    retries_used = 0

    # Step A: load https://muse.ai/robots.txt for same-origin credentialed fetches
    resp = None
    while True:
        try:
            resp = await page.goto("https://muse.ai/robots.txt", timeout=15000)
        except asyncio.CancelledError:
            raise
        except Exception:
            resp = None
        resp_status = int(getattr(resp, "status", 0) or 0) if resp is not None else 0
        resp_ok = bool(getattr(resp, "ok", False)) if resp is not None else False
        if resp is not None and resp_ok:
            break
        retryable = resp is None or resp_status in _TRANSIENT_WEB_HTTP_STATUSES
        if retryable and retries_used < budget:
            delay = retry_delays[retries_used]
            retries_used += 1
            await asyncio.sleep(delay)
            continue
        return {"ok": False, "code": "session_error"}
    if not str(page.url or "").startswith("https://muse.ai/"):
        return {"ok": False, "code": "session_error"}

    # Step B: fetch /api/session?vm_state=live
    data: dict[str, Any] = {}
    status = 0
    js_failed = False
    while True:
        js_failed = False
        try:
            raw_data = await page.evaluate(_FETCH_SESSION_ONLY_JS)
            data = raw_data if isinstance(raw_data, dict) else {}
            status = int(data.get("status", 0) or 0)
        except asyncio.CancelledError:
            raise
        except Exception:
            js_failed = True
            data = {}
            status = 0
        if not js_failed and status in (0, 401):
            await page.goto("about:blank")
            return {"ok": False, "code": "needs_login"}
        if not js_failed and status == 403:
            await page.goto("about:blank")
            return {"ok": False, "code": "access_denied"}
        if not js_failed and status == 200:
            break
        retryable = js_failed or status in _TRANSIENT_WEB_HTTP_STATUSES
        if retryable and retries_used < budget:
            delay = retry_delays[retries_used]
            retries_used += 1
            await asyncio.sleep(delay)
            continue
        await page.goto("about:blank")
        return {"ok": False, "code": "session_error" if js_failed else f"http_{status}"}

    # Step C: pin VM identifier by SHA-256
    vm_id = str(data.get("vm_id") or "")
    if not vm_id or hashlib.sha256(vm_id.encode("utf-8")).hexdigest() != expected_sha256:
        await page.goto("about:blank")
        return {"ok": False, "code": "vm_mismatch"}

    # Step D: fetch short-lived Hatch token when needed
    vm_state = str(data.get("vm_state") or "UNKNOWN")
    token_str = ""
    if need_token and vm_state not in _SLEEPING_STATES:
        tok_status = 0
        while True:
            tok_js_failed = False
            try:
                raw_tok = await page.evaluate(
                    _FETCH_HATCH_TOKEN_JS,
                    {"endpointUrl": data.get("endpoint_url", ""), "vmName": data.get("vm_name", "")},
                )
                tok = raw_tok if isinstance(raw_tok, dict) else {}
                token_str = str(tok.get("token") or "")
                tok_status = int(tok.get("token_status", 0) or 0)
            except asyncio.CancelledError:
                raise
            except Exception:
                tok_js_failed = True
                token_str = ""
                tok_status = 0
            if token_str:
                break
            retryable = tok_js_failed or tok_status in _TRANSIENT_WEB_HTTP_STATUSES
            if retryable and retries_used < budget:
                delay = retry_delays[retries_used]
                retries_used += 1
                await asyncio.sleep(delay)
                continue
            await page.goto("about:blank")
            return {"ok": False, "code": f"token_http_{tok_status}"}

    await page.goto("about:blank")
    return {
        "ok": True,
        "vm_id": vm_id,
        "vm_name": str(data.get("vm_name") or ""),
        "vm_state": vm_state,
        "token": token_str,
    }


async def _fetch_web_session(expected_sha256: str, *, need_token: bool = True) -> dict[str, Any]:
    from playwright.async_api import async_playwright

    home = Path.home()
    if os.getuid() == 0 or (home.stat().st_mode & 0o077):
        return {"ok": False, "code": "unsafe_home"}
    if (home / ".login-incomplete").exists():
        return {"ok": False, "code": "needs_login"}

    with (home / ".session.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": False, "code": "profile_busy"}

        async with async_playwright() as p:
            ctx = await p.chromium.launch_persistent_context(
                home / "profile",
                channel="chrome",
                chromium_sandbox=True,
                headless=True,
                service_workers="block",
                timeout=25000,
                args=["--window-size=1280,800", "--disable-dev-shm-usage", "--disable-gpu"],
                no_viewport=True,
            )
            try:
                page = ctx.pages[0]
                return await _fetch_web_session_on_page(
                    page, expected_sha256, need_token=need_token
                )
            finally:
                await ctx.close()


async def _open_noise_session(vm_id: str, vm_name: str, token: str):
    from musegadget.link_client import DeviceDescription, LinkSession

    stop = asyncio.Event()
    desc = DeviceDescription(
        node_id="web-control",
        display_name="web-control",
        version="0.1",
        commands={},
    )
    session = LinkSession(
        noise_host=NOISE_HOST,
        vm_id=vm_name or vm_id,
        vm_auth_token=token,
        device=desc,
        run_command=lambda *_a, **_kw: {"error": "disabled"},
        register_device=False,
    )
    runner = asyncio.create_task(session.run(stop))
    await session.wait_transport_ready(timeout=20.0)
    return session, stop, runner


_MAX_WATCH_CMD_BYTES = 65536
_OVERSIZED_LINE = object()


async def _close_noise_session(stop: asyncio.Event | None, runner: asyncio.Task | None) -> None:
    if stop is not None:
        stop.set()
    if runner is not None:
        runner.cancel()
        try:
            await runner
        except BaseException:
            pass


def _is_transport_drop(exc: BaseException, runner: Any) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, OSError, EOFError)):
        return True
    if type(exc).__name__.startswith("ConnectionClosed"):
        return True
    if (
        not isinstance(exc, (ValueError, ArtifactError, asyncio.CancelledError))
        and runner is not None
        and callable(getattr(runner, "done", None))
        and runner.done()
    ):
        return True
    return False


DEFAULT_STREAM_STALL_TIMEOUT_SEC = 15.0
DEFAULT_WORKSPACE_STREAM_RETRIES = 3
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)


def _extract_stream_headers(stream: Any) -> dict[str, str]:
    raw_headers = getattr(stream, "headers", None)
    out: dict[str, str] = {}
    if isinstance(raw_headers, dict):
        for k, v in raw_headers.items():
            out[str(k).strip().lower()] = str(v).strip()
        return out
    if raw_headers:
        for item in raw_headers:
            k = getattr(item, "key", None)
            v = getattr(item, "value", None)
            if k is None and isinstance(item, (tuple, list)) and len(item) >= 2:
                k, v = item[0], item[1]
            if k is not None and v is not None:
                out[str(k).strip().lower()] = str(v).strip()
    return out


def _parse_content_range(value: str) -> tuple[int, int, int | None] | None:
    m = _CONTENT_RANGE_RE.fullmatch(str(value or "").strip())
    if not m:
        return None
    start = int(m.group(1))
    end = int(m.group(2))
    total = None if m.group(3) == "*" else int(m.group(3))
    if end < start:
        return None
    if total is not None and end >= total:
        return None
    return start, end, total


def _make_noise_header(key: str, value: str) -> Any:
    try:
        from musegadget.noise.envelope import Header

        return Header(key, value)
    except Exception:
        return (key, value)


def _safe_etag(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = str(value).strip()
    if not cleaned or len(cleaned) > 256 or "\r" in cleaned or "\n" in cleaned:
        return None
    return cleaned


def _is_strong_etag(etag: str | None) -> bool:
    """RFC 9110 §13.1.5 forbids weak ETags (``W/...``) in ``If-Range`` headers."""
    return bool(etag) and not str(etag).startswith(("W/", "w/"))


async def _stream_binary_media(
    session: Any,
    path: str,
    *,
    max_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
    stall_timeout_sec: float = DEFAULT_STREAM_STALL_TIMEOUT_SEC,
) -> tuple[int, bytes]:
    chunks: list[bytes] = []
    total = 0
    stall_to = max(1.0, float(stall_timeout_sec))
    async with session.stream_http("GET", path, max_buffer_bytes=max_bytes + 4096) as stream:
        status = int(getattr(stream, "status", 0) or 0)
        if status != 200:
            return status, b""
        aiter = stream.__aiter__()
        while True:
            try:
                chunk = await asyncio.wait_for(aiter.__anext__(), timeout=stall_to)
            except StopAsyncIteration:
                break
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise ArtifactError("streamed media exceeded byte limit")
            chunks.append(chunk)
    return status, b"".join(chunks)


async def _list_approvals_on_session(session: Any, vm_state: str) -> dict[str, Any]:
    res = await session.request("GET", "/approvals", timeout=12.0, service="sentinel")
    status = int(res.get("status", 0) or 0)
    if status != 200:
        return {"ok": False, "code": f"sentinel_http_{status}"}
    body = res.get("response") or {}
    result = body.get("result") if isinstance(body, dict) and isinstance(body.get("result"), dict) else body
    snap = parse_approvals_snapshot(result if isinstance(result, dict) else {})
    return {
        "ok": True,
        "vm_state": vm_state,
        "schema_version": snap.schema_version,
        "pending": [r.as_safe_dict() for r in snap.pending],
        "recent_count": len(snap.recent),
    }


async def cmd_list_approvals(expected_sha256: str) -> dict[str, Any]:
    sess_info = await _fetch_web_session(expected_sha256, need_token=True)
    if not sess_info.get("ok"):
        return sess_info
    if sess_info["vm_state"] in _SLEEPING_STATES:
        return {"ok": False, "code": "vm_sleeping", "vm_state": sess_info["vm_state"]}

    try:
        session, stop, runner = await _open_noise_session(
            sess_info["vm_id"], sess_info["vm_name"], sess_info["token"]
        )
    except (ConnectionError, TimeoutError):
        return {"ok": False, "code": "vm_sleeping", "vm_state": sess_info["vm_state"]}
    try:
        return await _list_approvals_on_session(session, sess_info["vm_state"])
    finally:
        await _close_noise_session(stop, runner)


async def _decide_approval_on_session(
    session: Any,
    aid: str,
    decision: str,
    *,
    expected_request_hash: str | None = None,
) -> dict[str, Any]:
    from musegadget.noise.envelope import Header

    encoded_id = urllib.parse.quote(aid, safe="")

    # Pre-submit integrity check: re-fetch the live approval from sentinel
    # ``GET /approvals`` first (matching the exact schema and request_hash
    # of ``approvals.snapshot`` / ``list-approvals``), falling back to
    # ``GET /approvals/{id}`` only when the item is not in the list view.
    remote_raw: dict[str, Any] | None = None
    remote_rec = None
    list_res = await session.request(
        "GET",
        "/approvals",
        timeout=12.0,
        service="sentinel",
    )
    list_status = int(list_res.get("status", 0) or 0)
    if list_status == 200:
        list_body = list_res.get("response") or {}
        list_result = (
            list_body.get("result")
            if isinstance(list_body, dict) and isinstance(list_body.get("result"), dict)
            else list_body
        )
        if isinstance(list_result, dict):
            snap = parse_approvals_snapshot(list_result)
            for rec in snap.pending:
                if rec.approval_id == aid:
                    remote_rec = rec
                    break
            if remote_rec is None:
                for rec in snap.recent:
                    if rec.approval_id == aid:
                        remote_rec = rec
                        break
            for bucket_key in ("pending_approvals", "recent_approvals", "approvals"):
                items = list_result.get(bucket_key)
                if not isinstance(items, list):
                    continue
                for item in items:
                    if isinstance(item, dict) and str(item.get("approval_id") or item.get("id") or "").strip() == aid:
                        remote_raw = item
                        break
                if remote_raw is not None:
                    break

    if remote_rec is None:
        detail_res = await session.request(
            "GET",
            f"/approvals/{encoded_id}",
            timeout=12.0,
            service="sentinel",
        )
        detail_status = int(detail_res.get("status", 0) or 0)
        if detail_status == 410:
            return {"ok": False, "outcome": "expired", "approval_id": aid, "http_status": detail_status}
        if detail_status in (400, 403, 404):
            return {"ok": False, "outcome": "rejected", "approval_id": aid, "http_status": detail_status}
        if detail_status != 200:
            return {"ok": False, "outcome": "unknown", "approval_id": aid, "code": f"preflight_http_{detail_status}"}

        detail_body = detail_res.get("response") or {}
        detail_result = (
            detail_body.get("result")
            if isinstance(detail_body, dict) and isinstance(detail_body.get("result"), dict)
            else detail_body
        )
        remote_raw = (
            detail_result.get("approval")
            if isinstance(detail_result, dict) and isinstance(detail_result.get("approval"), dict)
            else None
        )
        remote_rec = parse_approval_item(remote_raw) if remote_raw is not None else None

    if remote_rec is None or remote_rec.approval_id != aid:
        return {"ok": False, "outcome": "rejected", "approval_id": aid, "code": "preflight_invalid_approval"}
    if not remote_rec.is_pending:
        out_code = "expired" if remote_rec.status in ("expired", "cancelled") else "rejected"
        return {
            "ok": False,
            "outcome": out_code,
            "approval_id": aid,
            "remote_status": remote_rec.status,
            "code": f"already_{remote_rec.status}",
        }
    if remote_rec.is_sensitive_payment and decision == "allow_once":
        return {"ok": False, "outcome": "rejected", "approval_id": aid, "code": "payment_allow_blocked"}
    if expected_request_hash and remote_rec.request_hash != expected_request_hash:
        return {"ok": False, "outcome": "rejected", "approval_id": aid, "code": "request_hash_mismatch"}

    # Match Muse's advertised wire decision for deny (Muse advertises "deny"
    # rather than "deny_once" in decision_options); never escalate allow_once.
    wire_decision = decision
    if decision == "deny_once":
        advertised: set[str] = set()
        if isinstance(remote_raw, dict) and isinstance(remote_raw.get("decision_options"), list):
            for opt in remote_raw["decision_options"]:
                if isinstance(opt, dict) and isinstance(opt.get("kind"), str):
                    advertised.add(opt["kind"].strip())
        if "deny_once" in advertised:
            wire_decision = "deny_once"
        elif "deny" in advertised:
            wire_decision = "deny"
        elif "deny_for_this_task" in advertised:
            wire_decision = "deny_for_this_task"

    payload = json.dumps({"approval_id": aid, "decision": wire_decision}).encode("utf-8")
    res = await session.request(
        "POST",
        f"/approvals/{encoded_id}/decide",
        payload,
        headers=[Header("Content-Type", "application/json")],
        timeout=15.0,
        service="sentinel",
    )
    status = int(res.get("status", 0) or 0)
    body = res.get("response") or {}
    return classify_decide_response(
        approval_id=aid,
        decision=decision,
        http_status=status,
        body=body,
    )


async def cmd_decide_approval(
    expected_sha256: str,
    approval_id: str,
    decision: str,
    *,
    expected_request_hash: str | None = None,
) -> dict[str, Any]:
    aid = _validate_safe_path_id(approval_id, "approval_id")
    if decision not in ALLOWED_NATIVE_DECISIONS:
        return {"ok": False, "outcome": "rejected", "code": "invalid_decision"}

    sess_info = await _fetch_web_session(expected_sha256, need_token=True)
    if not sess_info.get("ok"):
        return {"ok": False, "outcome": "unknown", "code": sess_info.get("code", "session_error")}

    try:
        session, stop, runner = await _open_noise_session(
            sess_info["vm_id"], sess_info["vm_name"], sess_info["token"]
        )
    except (ConnectionError, TimeoutError):
        return {"ok": False, "outcome": "unknown", "code": "vm_sleeping", "vm_state": sess_info["vm_state"]}
    try:
        return await _decide_approval_on_session(
            session,
            aid,
            decision,
            expected_request_hash=expected_request_hash,
        )
    except Exception as exc:
        return {"ok": False, "outcome": "unknown", "approval_id": aid, "code": type(exc).__name__}
    finally:
        await _close_noise_session(stop, runner)


async def _fetch_browser_task_lease(session: Any, task_id: str) -> dict[str, Any]:
    """Read-only fetch of official ``GET /api/browser-task/{task_id}`` metadata."""
    if not task_id or not _SAFE_ID_RE.fullmatch(task_id):
        return {}
    try:
        res = await session.request(
            "GET", f"/api/browser-task/{task_id}", timeout=8.0, service="daemon"
        )
        if int(res.get("status", 0) or 0) != 200:
            return {}
        body = res.get("response") or {}
        result = body.get("result") if isinstance(body, dict) and isinstance(body.get("result"), dict) else body
        if not isinstance(result, dict):
            return {}
        lease = result.get("lease") if isinstance(result.get("lease"), dict) else {}
        return {
            "control_owner": str(lease.get("control_owner") or "").strip()[:64],
            "display": str(result.get("display") or "").strip()[:32],
            "display_width": int(result.get("width") or 0),
            "display_height": int(result.get("height") or 0),
        }
    except Exception:
        return {}


async def _capture_browser_on_session(
    session: Any,
    vm_state: str,
    *,
    task_id: str | None = None,
    action_id: str | None = None,
    session_id: str | None = None,
    if_none_match_sha256: str | None = None,
    include_task_lease: bool = False,
    allow_default_fallback: bool = False,
) -> dict[str, Any]:
    candidates: list[dict[str, Any]] = []
    if action_id:
        safe_aid = _validate_safe_path_id(action_id, "action_id")
        candidates.append(
            {
                "path": f"/api/browser-activity/actions/{safe_aid}/snapshot",
                "task_id": task_id or "",
                "task_session_id": "",
                "artifact_id": safe_aid,
                "kind": "browser_activity_snapshot",
            }
        )
    else:
        ctx_res = await session.request("GET", "/api/computer/context", timeout=12.0, service="daemon")
        ctx_status = int(ctx_res.get("status", 0) or 0)
        if ctx_status != 200:
            return {"ok": False, "code": f"context_http_{ctx_status}"}
        body = ctx_res.get("response") or {}
        result = body.get("result") if isinstance(body, dict) and isinstance(body.get("result"), dict) else body
        all_candidates = extract_preview_candidates(result)
        candidates, err_code, available_tasks = select_preview_candidates(
            all_candidates,
            task_id=task_id,
            session_id=session_id,
            allow_default_fallback=allow_default_fallback,
        )
        if err_code is not None:
            has_tagged_sessions = any(
                bool(str(c.get("task_session_id") or "").strip())
                for c in all_candidates
            )
            allowed_task_ids = set(available_tasks[:10])
            details_by_id: dict[str, dict[str, str]] = {}
            for cand in all_candidates:
                if not _candidate_in_scope(
                    cand,
                    session_id=session_id,
                    allow_default_fallback=allow_default_fallback,
                    has_tagged_sessions=has_tagged_sessions,
                ):
                    continue
                tid = str(cand.get("task_id") or "")
                if tid and tid in allowed_task_ids and tid not in details_by_id:
                    details_by_id[tid] = {
                        "task_id": tid,
                        "domain": str(cand.get("domain") or "")[:120],
                        "task_status": str(cand.get("task_status") or "")[:40],
                    }
            scoped_tasks = [tid for tid in available_tasks[:10] if tid in details_by_id]
            return {
                "ok": False,
                "code": err_code,
                "vm_state": vm_state,
                "available_tasks": scoped_tasks,
                "available_task_details": [details_by_id[tid] for tid in scoped_tasks],
            }

    if not candidates:
        return {"ok": False, "code": "no_active_browser_task", "vm_state": vm_state}

    want_skip_sha = str(if_none_match_sha256 or "").strip().lower()
    if want_skip_sha and len(want_skip_sha) == 64:
        first_cand = candidates[0]
        first_expected = str(first_cand.get("expected_sha256") or "").strip().lower()
        if first_expected == want_skip_sha:
            lease_meta = (
                await _fetch_browser_task_lease(session, str(first_cand.get("task_id") or ""))
                if include_task_lease
                else {}
            )
            return {
                "ok": True,
                "unchanged": True,
                "artifact_id": first_cand["artifact_id"],
                "task_id": first_cand["task_id"],
                "task_session_id": first_cand.get("task_session_id", ""),
                "source_kind": first_cand["kind"],
                "domain": first_cand.get("domain", ""),
                "page_title": first_cand.get("page_title", ""),
                "task_status": first_cand.get("task_status", ""),
                "control_owner": lease_meta.get("control_owner") or first_cand.get("control_owner", ""),
                "step_count": int(first_cand.get("step_count") or 0),
                "updated_at_ms": int(first_cand.get("updated_at_ms") or 0),
                "sha256": first_expected,
            }

    last_status = 0
    for cand in candidates[:4]:
        st, raw = await _stream_binary_media(session, cand["path"])
        last_status = st
        if st != 200 or not raw:
            continue
        try:
            meta = inspect_image_bytes(raw)
        except ArtifactError:
            continue
        actual_sha = hashlib.sha256(raw).hexdigest()
        expected_sha = str(cand.get("expected_sha256") or "").lower()
        if expected_sha and len(expected_sha) == 64 and actual_sha != expected_sha:
            continue
        lease_meta = (
            await _fetch_browser_task_lease(session, str(cand.get("task_id") or ""))
            if include_task_lease
            else {}
        )
        if want_skip_sha and actual_sha == want_skip_sha:
            return {
                "ok": True,
                "unchanged": True,
                "artifact_id": cand["artifact_id"],
                "task_id": cand["task_id"],
                "task_session_id": cand.get("task_session_id", ""),
                "source_kind": cand["kind"],
                "domain": cand.get("domain", ""),
                "page_title": cand.get("page_title", ""),
                "task_status": cand.get("task_status", ""),
                "control_owner": lease_meta.get("control_owner") or cand.get("control_owner", ""),
                "step_count": int(cand.get("step_count") or 0),
                "updated_at_ms": int(cand.get("updated_at_ms") or 0),
                "sha256": actual_sha,
            }
        return {
            "ok": True,
            "unchanged": False,
            "artifact_id": cand["artifact_id"],
            "task_id": cand["task_id"],
            "task_session_id": cand.get("task_session_id", ""),
            "source_kind": cand["kind"],
            "domain": cand.get("domain", ""),
            "page_title": cand.get("page_title", ""),
            "task_status": cand.get("task_status", ""),
            "control_owner": lease_meta.get("control_owner") or cand.get("control_owner", ""),
            "step_count": int(cand.get("step_count") or 0),
            "updated_at_ms": int(cand.get("updated_at_ms") or 0),
            "mime": meta.mime,
            "width": meta.width,
            "height": meta.height,
            "byte_size": len(raw),
            "sha256": actual_sha,
            "image_b64": base64.b64encode(raw).decode("ascii"),
        }
    return {"ok": False, "code": f"snapshot_unavailable_http_{last_status}"}


async def cmd_capture_browser(
    expected_sha256: str,
    *,
    task_id: str | None = None,
    action_id: str | None = None,
    session_id: str | None = None,
    if_none_match_sha256: str | None = None,
    include_task_lease: bool = False,
    allow_default_fallback: bool = False,
) -> dict[str, Any]:
    sess_info = await _fetch_web_session(expected_sha256, need_token=True)
    if not sess_info.get("ok"):
        return sess_info
    if sess_info["vm_state"] in _SLEEPING_STATES:
        return {"ok": False, "code": "vm_sleeping", "vm_state": sess_info["vm_state"]}

    try:
        session, stop, runner = await _open_noise_session(
            sess_info["vm_id"], sess_info["vm_name"], sess_info["token"]
        )
    except (ConnectionError, TimeoutError):
        return {"ok": False, "code": "vm_sleeping", "vm_state": sess_info["vm_state"]}
    try:
        return await _capture_browser_on_session(
            session,
            sess_info["vm_state"],
            task_id=task_id,
            action_id=action_id,
            session_id=session_id,
            if_none_match_sha256=if_none_match_sha256,
            include_task_lease=include_task_lease,
            allow_default_fallback=allow_default_fallback,
        )
    finally:
        await _close_noise_session(stop, runner)


async def cmd_watch_browser(
    expected_sha256: str,
    *,
    max_duration_sec: float = 120.0,
    idle_timeout_sec: float = 45.0,
    stdin_readline: Callable[[], Awaitable[bytes]] | None = None,
    emit: Callable[[dict[str, Any]], None] = _emit,
) -> int:
    """Interactive NDJSON stdio streaming loop reusing ONE Noise LinkSession.

    Fetches the short-lived gateway token once (closing Playwright Chromium
    before opening Noise), then handles ``capture`` / ``ping`` / ``stop``
    commands over stdin until EOF, ``stop``, ``idle_timeout``, or
    ``max_duration``.
    """
    max_dur = max(0.01, float(max_duration_sec))
    idle_to = max(0.01, float(idle_timeout_sec))

    sess_info = await _fetch_web_session(expected_sha256, need_token=True)
    if not sess_info.get("ok"):
        emit({"type": "error", "ok": False, "code": str(sess_info.get("code") or "session_error")})
        return 1
    vm_state = str(sess_info.get("vm_state") or "UNKNOWN")
    if vm_state in _SLEEPING_STATES:
        emit({"type": "error", "ok": False, "code": "vm_sleeping", "vm_state": vm_state})
        return 1

    vm_id = str(sess_info.get("vm_id") or "")
    vm_name = str(sess_info.get("vm_name") or "")
    token = str(sess_info.get("token") or "")

    session: Any = None
    stop: asyncio.Event | None = None
    runner: asyncio.Task | None = None
    try:
        session, stop, runner = await _open_noise_session(vm_id, vm_name, token)
    except Exception as exc:
        if isinstance(exc, (ConnectionError, TimeoutError, OSError)) or type(exc).__name__.startswith("ConnectionClosed"):
            emit({"type": "error", "ok": False, "code": "vm_sleeping", "vm_state": vm_state})
            return 1
        raise

    loop = asyncio.get_running_loop()
    stdin_transport: asyncio.BaseTransport | None = None
    stdin_buf = bytearray()
    stdin_eof = False

    try:
        if stdin_readline is None:
            reader = asyncio.StreamReader(limit=_MAX_WATCH_CMD_BYTES)
            protocol = asyncio.StreamReaderProtocol(reader)
            try:
                stdin_transport, _ = await loop.connect_read_pipe(lambda: protocol, sys.stdin.buffer)
            except (PermissionError, OSError):
                async def _read_line() -> bytes | object:
                    return b""
            else:
                async def _read_line() -> bytes | object:
                    nonlocal stdin_eof
                    oversized = False
                    while True:
                        nl_idx = stdin_buf.find(b"\n")
                        if nl_idx != -1:
                            line = bytes(stdin_buf[: nl_idx + 1])
                            del stdin_buf[: nl_idx + 1]
                            if oversized or len(line) > _MAX_WATCH_CMD_BYTES:
                                return _OVERSIZED_LINE
                            return line
                        if len(stdin_buf) > _MAX_WATCH_CMD_BYTES:
                            oversized = True
                            stdin_buf.clear()
                        if stdin_eof:
                            if oversized:
                                return _OVERSIZED_LINE
                            if stdin_buf:
                                line = bytes(stdin_buf)
                                stdin_buf.clear()
                                return line
                            return b""
                        chunk = await reader.read(4096)
                        if not chunk:
                            stdin_eof = True
                            continue
                        if oversized:
                            nl = chunk.find(b"\n")
                            if nl != -1:
                                stdin_buf.extend(chunk[nl + 1 :])
                                return _OVERSIZED_LINE
                            continue
                        stdin_buf.extend(chunk)
        else:
            async def _read_line() -> bytes | object:
                raw = await stdin_readline()
                if len(raw) > _MAX_WATCH_CMD_BYTES:
                    return _OVERSIZED_LINE
                return raw

        emit({"type": "ready", "ok": True, "vm_state": vm_state})

        deadline = loop.time() + max_dur
        malformed_count = 0

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                emit({"type": "stopped", "ok": True, "reason": "max_duration"})
                return 0

            wait_timeout = min(idle_to, remaining)
            timed_by_max = remaining <= idle_to
            try:
                raw_line = await asyncio.wait_for(_read_line(), timeout=wait_timeout)
            except asyncio.TimeoutError:
                reason = "max_duration" if (timed_by_max or (deadline - loop.time()) <= 0.0) else "idle_timeout"
                emit({"type": "stopped", "ok": True, "reason": reason})
                return 0

            if raw_line is _OVERSIZED_LINE:
                malformed_count += 1
                emit({"type": "frame", "ok": False, "code": "invalid_command"})
                if malformed_count >= 3:
                    return 1
                continue

            assert isinstance(raw_line, (bytes, bytearray))
            if not raw_line:
                emit({"type": "stopped", "ok": True, "reason": "eof"})
                return 0

            try:
                text = raw_line.decode("utf-8", "strict").strip()
                req = json.loads(text)
            except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
                malformed_count += 1
                emit({"type": "frame", "ok": False, "code": "invalid_command"})
                if malformed_count >= 3:
                    return 1
                continue

            if not isinstance(req, dict):
                malformed_count += 1
                emit({"type": "frame", "ok": False, "code": "invalid_command"})
                if malformed_count >= 3:
                    return 1
                continue

            cmd = req.get("cmd")
            if cmd == "stop":
                emit({"type": "stopped", "ok": True, "reason": "stop_requested"})
                return 0
            if cmd == "ping":
                malformed_count = 0
                emit({"type": "pong", "ok": True})
                continue
            if cmd != "capture":
                malformed_count += 1
                emit({"type": "frame", "ok": False, "code": "invalid_command"})
                if malformed_count >= 3:
                    return 1
                continue

            malformed_count = 0
            try:
                raw_task_id = req.get("task_id")
                if raw_task_id is not None and raw_task_id != "":
                    if not isinstance(raw_task_id, str):
                        raise ValueError("invalid task_id")
                    task_id_val: str | None = _validate_safe_path_id(raw_task_id, "task_id")
                else:
                    task_id_val = None

                raw_action_id = req.get("action_id")
                if raw_action_id is not None and raw_action_id != "":
                    if not isinstance(raw_action_id, str):
                        raise ValueError("invalid action_id")
                    action_id_val: str | None = _validate_safe_path_id(raw_action_id, "action_id")
                else:
                    action_id_val = None

                raw_session_id = req.get("session_id")
                if raw_session_id is not None and raw_session_id != "":
                    if not isinstance(raw_session_id, str):
                        raise ValueError("invalid session_id")
                    session_id_val: str | None = _validate_safe_path_id(raw_session_id, "session_id")
                else:
                    session_id_val = None

                raw_if_none_match = req.get("if_none_match_sha256")
                if raw_if_none_match is not None and raw_if_none_match != "":
                    if not isinstance(raw_if_none_match, str):
                        raise ValueError("invalid if_none_match_sha256")
                    digest = raw_if_none_match.strip().lower()
                    if not _SHA256_RE.fullmatch(digest):
                        raise ValueError("invalid if_none_match_sha256")
                    if_none_match_val: str | None = digest
                else:
                    if_none_match_val = None
            except ValueError:
                emit({"type": "frame", "ok": False, "code": "invalid_request"})
                continue

            include_task_lease_val = bool(req.get("include_task_lease", False))
            allow_default_fallback_val = bool(req.get("allow_default_fallback", False))

            reconnected = False
            if runner is not None and callable(getattr(runner, "done", None)) and runner.done():
                await _close_noise_session(stop, runner)
                stop = None
                runner = None
                try:
                    session, stop, runner = await _open_noise_session(vm_id, vm_name, token)
                    reconnected = True
                except Exception:
                    emit({"type": "frame", "ok": False, "code": "session_closed", "fatal": True})
                    return 1

            try:
                res = await _capture_browser_on_session(
                    session,
                    vm_state,
                    task_id=task_id_val,
                    action_id=action_id_val,
                    session_id=session_id_val,
                    if_none_match_sha256=if_none_match_val,
                    include_task_lease=include_task_lease_val,
                    allow_default_fallback=allow_default_fallback_val,
                )
            except (ValueError, ArtifactError) as exc:
                emit({"type": "frame", "ok": False, "code": type(exc).__name__})
                continue
            except Exception as exc:
                if _is_transport_drop(exc, runner):
                    if reconnected:
                        emit({"type": "frame", "ok": False, "code": "session_closed", "fatal": True})
                        return 1
                    await _close_noise_session(stop, runner)
                    stop = None
                    runner = None
                    try:
                        session, stop, runner = await _open_noise_session(vm_id, vm_name, token)
                        res = await _capture_browser_on_session(
                            session,
                            vm_state,
                            task_id=task_id_val,
                            action_id=action_id_val,
                            session_id=session_id_val,
                            if_none_match_sha256=if_none_match_val,
                            include_task_lease=include_task_lease_val,
                            allow_default_fallback=allow_default_fallback_val,
                        )
                    except Exception:
                        emit({"type": "frame", "ok": False, "code": "session_closed", "fatal": True})
                        return 1
                else:
                    emit({"type": "frame", "ok": False, "code": type(exc).__name__})
                    continue

            emit({"type": "frame", **res})
    finally:
        if stdin_transport is not None:
            try:
                stdin_transport.close()
            except Exception:
                pass
        await _close_noise_session(stop, runner)


async def _stream_one_workspace_file(
    sess_info: dict[str, Any],
    norm_path: str,
    encoded_http_path: str,
    filename: str,
    *,
    cap: int,
    retries: int,
    stall_to: float,
    session_state: dict[str, Any],
) -> tuple[dict[str, Any], bytes]:
    """Stream one validated workspace file reusing ``session_state`` when healthy.

    Leaves the Noise session open on clean stream completion (200/206 complete, 404,
    or non-retryable 4xx). Closes and clears ``session_state`` on any retryable
    transport error, ``ArtifactError``, cancellation, or unexpected exception so
    subsequent files in a batch never read corrupt framing.
    """
    retry_delays = (0.5, 1.5, 3.0, 4.0, 5.0)
    buf = bytearray()
    expected_total: int | None = None
    etag: str | None = None
    accepts_ranges = False
    last_err_type = ""
    attempts_made = 0
    connect_failures = 0

    for attempt in range(retries + 1):
        attempts_made = attempt + 1
        session = session_state.get("session")
        stop = session_state.get("stop")
        runner = session_state.get("runner")
        if session is None or (callable(getattr(runner, "done", None)) and runner.done()):
            if stop is not None or runner is not None:
                await _close_noise_session(stop, runner)
                session_state["session"] = None
                session_state["stop"] = None
                session_state["runner"] = None
            try:
                session, stop, runner = await _open_noise_session(
                    sess_info["vm_id"], sess_info["vm_name"], sess_info["token"]
                )
                session_state["session"] = session
                session_state["stop"] = stop
                session_state["runner"] = runner
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                connect_failures += 1
                last_err_type = type(exc).__name__
                if attempt < retries:
                    await asyncio.sleep(retry_delays[min(attempt, len(retry_delays) - 1)])
                    continue
                if len(buf) == 0 and connect_failures == attempts_made:
                    return {"ok": False, "code": "vm_sleeping", "vm_state": sess_info["vm_state"]}, b""
                return (
                    {
                        "ok": False,
                        "code": "stream_error",
                        "error_type": last_err_type,
                        "bytes_received": len(buf),
                        "attempts": attempts_made,
                    },
                    b"",
                )

        retry_needed = False
        close_session = True
        try:
            req_headers: list[Any] = []
            resume_offset = 0
            if len(buf) > 0 and accepts_ranges:
                resume_offset = len(buf)
                req_headers.append(_make_noise_header("Range", f"bytes={resume_offset}-"))
                if _is_strong_etag(etag):
                    req_headers.append(_make_noise_header("If-Range", etag))
            elif len(buf) > 0:
                buf.clear()
                expected_total = None

            stream_kw: dict[str, Any] = {"max_buffer_bytes": cap + 4096}
            if req_headers:
                stream_kw["headers"] = req_headers

            async with session.stream_http("GET", encoded_http_path, **stream_kw) as stream:
                status = int(getattr(stream, "status", 0) or 0)
                hdrs = _extract_stream_headers(stream)

                if status == 404:
                    close_session = False
                    return {"ok": False, "code": "file_not_found", "status": status}, b""

                if status == 416:
                    if expected_total is not None and len(buf) == expected_total and len(buf) > 0:
                        close_session = False
                        break
                    # File shrank or changed on VM; restart cleanly from byte 0
                    buf.clear()
                    expected_total = None
                    etag = None
                    accepts_ranges = False
                    last_err_type = "RangeNotSatisfiable"
                    retry_needed = True
                elif status == 200:
                    buf.clear()
                    expected_total = None
                    etag = _safe_etag(hdrs.get("etag"))
                    accepts_ranges = "bytes" in hdrs.get("accept-ranges", "").lower()
                    raw_cl = hdrs.get("content-length")
                    if raw_cl is not None:
                        try:
                            cl = int(raw_cl)
                        except ValueError:
                            cl = -1
                        if cl > cap:
                            raise ArtifactError("streamed media exceeded byte limit")
                        if cl >= 0:
                            expected_total = cl
                elif status == 206 and resume_offset > 0:
                    cr = _parse_content_range(hdrs.get("content-range", ""))
                    resp_etag = _safe_etag(hdrs.get("etag"))
                    etag_changed = bool(etag and resp_etag and resp_etag != etag)
                    if cr is None or cr[0] != resume_offset or etag_changed:
                        buf.clear()
                        expected_total = None
                        etag = None
                        accepts_ranges = False
                        last_err_type = "RangeMismatch"
                        retry_needed = True
                    else:
                        _start, _end, total_len = cr
                        if total_len is not None:
                            if total_len > cap:
                                raise ArtifactError("streamed media exceeded byte limit")
                            if expected_total is not None and total_len != expected_total:
                                buf.clear()
                                expected_total = None
                                etag = None
                                accepts_ranges = False
                                last_err_type = "ContentLengthChanged"
                                retry_needed = True
                            else:
                                expected_total = total_len
                        if not retry_needed:
                            if resp_etag:
                                etag = resp_etag
                            accepts_ranges = True
                elif status == 429 or status >= 500:
                    last_err_type = f"Http{status}"
                    retry_needed = True
                else:
                    close_session = False
                    return {"ok": False, "code": f"daemon_http_{status}", "status": status}, b""

                if not retry_needed:
                    aiter = stream.__aiter__()
                    while True:
                        try:
                            chunk = await asyncio.wait_for(aiter.__anext__(), timeout=stall_to)
                        except StopAsyncIteration:
                            break
                        if not chunk:
                            continue
                        if len(buf) + len(chunk) > cap:
                            raise ArtifactError("streamed media exceeded byte limit")
                        buf.extend(chunk)

                    if expected_total is not None and len(buf) < expected_total:
                        last_err_type = "TruncatedStream"
                        retry_needed = True
                    elif expected_total is not None and len(buf) > expected_total:
                        buf.clear()
                        expected_total = None
                        etag = None
                        accepts_ranges = False
                        last_err_type = "OversizedStream"
                        retry_needed = True
                    else:
                        close_session = False
        except ArtifactError:
            return {"ok": False, "code": "file_too_large", "max_bytes": cap}, b""
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_err_type = type(exc).__name__
            retry_needed = True
        finally:
            if close_session:
                await _close_noise_session(stop, runner)
                session_state["session"] = None
                session_state["stop"] = None
                session_state["runner"] = None

        if not retry_needed:
            break
        if attempt < retries:
            await asyncio.sleep(retry_delays[min(attempt, len(retry_delays) - 1)])
            continue
        return (
            {
                "ok": False,
                "code": "stream_error",
                "error_type": last_err_type or "StreamError",
                "bytes_received": len(buf),
                "attempts": attempts_made,
            },
            b"",
        )

    raw = bytes(buf)
    if not raw:
        return {"ok": False, "code": "empty_file"}, b""

    digest = hashlib.sha256(raw).hexdigest()
    return (
        {
            "ok": True,
            "path": norm_path,
            "filename": filename,
            "byte_len": len(raw),
            "sha256": digest,
            "attempts": attempts_made,
        },
        raw,
    )


async def cmd_fetch_workspace_file(
    expected_sha256: str,
    sandbox_path: str,
    *,
    max_bytes: int = DEFAULT_MAX_WORKSPACE_FILE_BYTES,
    max_retries: int = DEFAULT_WORKSPACE_STREAM_RETRIES,
    stall_timeout_sec: float = DEFAULT_STREAM_STALL_TIMEOUT_SEC,
) -> tuple[dict[str, Any], bytes]:
    """Stream an allowlisted ``sandbox://workspace/...`` file from the Muse VM over Noise.

    Resumes transparently across transient Noise WebSocket drops or mid-stream stalls
    using HTTP ``Range`` / ``If-Range`` (206 Partial Content) while reusing the already
    fetched short-lived session token without re-launching Chromium.
    """
    try:
        norm_path, encoded_http_path, filename = validate_workspace_sandbox_path(sandbox_path)
    except ValueError:
        return {"ok": False, "code": "invalid_workspace_path"}, b""

    cap = max(1024, min(HARD_MAX_WORKSPACE_FILE_BYTES, int(max_bytes)))
    stall_to = max(0.05, float(stall_timeout_sec))
    retries = max(0, min(5, int(max_retries)))

    sess_info = await _fetch_web_session(expected_sha256, need_token=True)
    if not sess_info.get("ok"):
        return sess_info, b""
    if sess_info["vm_state"] in _SLEEPING_STATES:
        return {"ok": False, "code": "vm_sleeping", "vm_state": sess_info["vm_state"]}, b""

    session_state: dict[str, Any] = {"session": None, "stop": None, "runner": None}
    try:
        return await _stream_one_workspace_file(
            sess_info,
            norm_path,
            encoded_http_path,
            filename,
            cap=cap,
            retries=retries,
            stall_to=stall_to,
            session_state=session_state,
        )
    finally:
        if session_state["stop"] is not None or session_state["runner"] is not None:
            await _close_noise_session(session_state["stop"], session_state["runner"])
            session_state["session"] = None
            session_state["stop"] = None
            session_state["runner"] = None


async def cmd_fetch_workspace_files(
    expected_sha256: str,
    sandbox_paths: list[str],
    *,
    max_bytes: int = DEFAULT_MAX_WORKSPACE_FILE_BYTES,
    max_retries: int = DEFAULT_WORKSPACE_STREAM_RETRIES,
    stall_timeout_sec: float = DEFAULT_STREAM_STALL_TIMEOUT_SEC,
    emit_file: Any = None,
) -> int:
    """Fetch a batch of allowlisted workspace files using ONE Chrome session & token.

    Emits one framed record per requested path (or a single ``session_error: True``
    frame if the shared Chrome/token lookup fails) while freeing each file buffer
    immediately after emission so peak worker memory stays bounded to one file.
    """
    parsed: list[tuple[str, str, str] | None] = []
    any_valid = False
    for raw_path in sandbox_paths:
        try:
            parsed.append(validate_workspace_sandbox_path(raw_path))
            any_valid = True
        except ValueError:
            parsed.append(None)

    def _emit_one(meta: dict[str, Any], payload: bytes = b"") -> None:
        if callable(emit_file):
            emit_file(meta, payload)

    if not any_valid:
        for i in range(len(parsed)):
            _emit_one({"ok": False, "index": i, "code": "invalid_workspace_path"}, b"")
        return 1

    cap = max(1024, min(HARD_MAX_WORKSPACE_FILE_BYTES, int(max_bytes)))
    stall_to = max(0.05, float(stall_timeout_sec))
    retries = max(0, min(5, int(max_retries)))

    sess_info = await _fetch_web_session(expected_sha256, need_token=True)
    if not sess_info.get("ok"):
        _emit_one({"ok": False, "session_error": True, **sess_info}, b"")
        return 1
    if sess_info["vm_state"] in _SLEEPING_STATES:
        _emit_one(
            {
                "ok": False,
                "session_error": True,
                "code": "vm_sleeping",
                "vm_state": sess_info["vm_state"],
            },
            b"",
        )
        return 1

    any_ok = False
    session_state: dict[str, Any] = {"session": None, "stop": None, "runner": None}
    try:
        for i, item in enumerate(parsed):
            if item is None:
                _emit_one({"ok": False, "index": i, "code": "invalid_workspace_path"}, b"")
                continue
            norm_path, encoded_http_path, filename = item
            meta, raw = await _stream_one_workspace_file(
                sess_info,
                norm_path,
                encoded_http_path,
                filename,
                cap=cap,
                retries=retries,
                stall_to=stall_to,
                session_state=session_state,
            )
            if meta.get("ok"):
                any_ok = True
                _emit_one({"index": i, **meta}, raw)
            else:
                _emit_one({"index": i, **meta}, b"")
            del raw
    finally:
        if session_state["stop"] is not None or session_state["runner"] is not None:
            await _close_noise_session(session_state["stop"], session_state["runner"])
            session_state["session"] = None
            session_state["stop"] = None
            session_state["runner"] = None
    return 0 if any_ok else 1


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Isolated Muse Web Noise control worker")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list-approvals")
    p_list.add_argument("expected_sha256")

    p_dec = sub.add_parser("decide-approval")
    p_dec.add_argument("expected_sha256")
    p_dec.add_argument("approval_id")
    p_dec.add_argument("decision", choices=sorted(ALLOWED_NATIVE_DECISIONS))
    p_dec.add_argument("--expected-hash", default=None)

    p_cap = sub.add_parser("capture-browser")
    p_cap.add_argument("expected_sha256")
    p_cap.add_argument("--task-id", default=None)
    p_cap.add_argument("--action-id", default=None)
    p_cap.add_argument("--session-id", default=None)
    p_cap.add_argument("--if-none-match-sha256", default=None)
    p_cap.add_argument("--include-task-lease", action="store_true")
    p_cap.add_argument("--allow-default-session-fallback", action="store_true")

    p_watch = sub.add_parser("watch-browser")
    p_watch.add_argument("expected_sha256")
    p_watch.add_argument("--max-duration-sec", type=float, default=120.0)
    p_watch.add_argument("--idle-timeout-sec", type=float, default=45.0)

    p_fetch = sub.add_parser("fetch-workspace-file")
    p_fetch.add_argument("expected_sha256")
    p_fetch.add_argument("sandbox_path")
    p_fetch.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_WORKSPACE_FILE_BYTES)

    p_fetch_batch = sub.add_parser("fetch-workspace-files")
    p_fetch_batch.add_argument("expected_sha256")
    p_fetch_batch.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_WORKSPACE_FILE_BYTES)
    p_fetch_batch.add_argument("sandbox_paths", nargs="+")
    return p


async def _dispatch(args: argparse.Namespace) -> int:
    os.umask(0o077)
    if not _SHA256_RE.fullmatch(args.expected_sha256):
        _emit({"ok": False, "code": "invalid_vm_sha256"})
        return 2
    task = asyncio.current_task()
    if task is not None and os.name == "posix":
        try:
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
        except NotImplementedError:
            pass

    if args.cmd == "watch-browser":
        proto_stdout = sys.stdout
        sys.stdout = sys.stderr

        def _proto_emit(payload: dict[str, Any]) -> None:
            try:
                proto_stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
                proto_stdout.flush()
            except BrokenPipeError:
                if proto_stdout is sys.__stdout__:
                    try:
                        devnull_fd = os.open(os.devnull, os.O_WRONLY)
                        try:
                            os.dup2(devnull_fd, proto_stdout.fileno())
                        finally:
                            os.close(devnull_fd)
                    except OSError:
                        pass

        max_dur = max(5.0, min(180.0, float(args.max_duration_sec)))
        idle_to = max(5.0, min(120.0, float(args.idle_timeout_sec)))
        try:
            return await cmd_watch_browser(
                args.expected_sha256,
                max_duration_sec=max_dur,
                idle_timeout_sec=idle_to,
                emit=_proto_emit,
            )
        except asyncio.CancelledError:
            _proto_emit({"type": "stopped", "ok": True, "reason": "cancelled"})
            return 130
        except Exception as exc:
            _proto_emit({"type": "error", "ok": False, "code": type(exc).__name__})
            return 1
        finally:
            sys.stdout = proto_stdout

    if args.cmd in ("fetch-workspace-file", "fetch-workspace-files"):
        raw_fd = os.dup(1)
        proto_bin = os.fdopen(raw_fd, "wb")
        try:
            os.dup2(2, 1)
        except OSError:
            pass
        sys.stdout = sys.stderr

        def _write_framed(meta: dict[str, Any], payload: bytes = b"") -> None:
            try:
                header = (json.dumps(meta, ensure_ascii=False) + "\n").encode("utf-8")
                proto_bin.write(header)
                if payload:
                    proto_bin.write(payload)
                proto_bin.flush()
            except BrokenPipeError:
                pass

        try:
            if args.cmd == "fetch-workspace-file":
                meta, raw_bytes = await cmd_fetch_workspace_file(
                    args.expected_sha256,
                    args.sandbox_path,
                    max_bytes=int(args.max_bytes),
                )
                _write_framed(meta, raw_bytes if meta.get("ok") else b"")
                return 0 if meta.get("ok") else 1
            return await cmd_fetch_workspace_files(
                args.expected_sha256,
                list(args.sandbox_paths),
                max_bytes=int(args.max_bytes),
                emit_file=_write_framed,
            )
        except asyncio.CancelledError:
            _write_framed(
                {
                    "ok": False,
                    "session_error": args.cmd == "fetch-workspace-files",
                    "code": "cancelled",
                }
            )
            return 130
        except Exception as exc:
            _write_framed(
                {
                    "ok": False,
                    "session_error": args.cmd == "fetch-workspace-files",
                    "code": type(exc).__name__,
                }
            )
            return 1
        finally:
            try:
                proto_bin.close()
            except OSError:
                pass

    try:
        if args.cmd == "list-approvals":
            res = await cmd_list_approvals(args.expected_sha256)
        elif args.cmd == "decide-approval":
            res = await cmd_decide_approval(
                args.expected_sha256,
                args.approval_id,
                args.decision,
                expected_request_hash=args.expected_hash,
            )
        elif args.cmd == "capture-browser":
            res = await cmd_capture_browser(
                args.expected_sha256,
                task_id=args.task_id,
                action_id=args.action_id,
                session_id=args.session_id,
                if_none_match_sha256=args.if_none_match_sha256,
                include_task_lease=bool(args.include_task_lease),
                allow_default_fallback=bool(args.allow_default_session_fallback),
            )
        else:
            res = {"ok": False, "code": "unknown_cmd"}
    except (ValueError, ArtifactError) as exc:
        _emit({"ok": False, "outcome": "rejected", "code": type(exc).__name__})
        return 1
    except asyncio.CancelledError:
        _emit({"ok": False, "outcome": "unknown", "code": "cancelled"})
        return 130
    except Exception as exc:
        _emit({"ok": False, "outcome": "unknown", "code": type(exc).__name__})
        return 1

    _emit(res)
    return 0 if res.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    return asyncio.run(_dispatch(args))


if __name__ == "__main__":
    raise SystemExit(main())
