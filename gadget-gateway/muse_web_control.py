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
from pathlib import Path
from typing import Any

# Ensure sibling gateway modules are importable when launched with -E -s
_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from muse_artifacts import DEFAULT_MAX_ARTIFACT_BYTES, ArtifactError, inspect_image_bytes
from muse_native_approvals import (
    ALLOWED_NATIVE_DECISIONS,
    parse_approval_item,
    parse_approvals_snapshot,
)

NOISE_HOST = "hatch.metaaivm.com"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SLEEPING_STATES = frozenset({"OFF", "STOPPED", "SUSPENDED", "DISABLED"})

_FETCH_SESSION_AND_TOKEN_JS = """async (needToken) => {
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
    const out = {status: 200, vm_id: vmId, vm_name: vmName, vm_state: vmState};
    if (!needToken || !vmId) return out;
    const tr = await fetch("/api/hatch/token", {
        method: "POST",
        headers: {"content-type": "application/json", "x-app-id": "hatch-web"},
        credentials: "same-origin", redirect: "manual",
        body: JSON.stringify({vmAddress: endpointUrl, vmName: vmName}),
        signal: AbortSignal.timeout(8000),
    });
    if (!tr.ok) {
        out.token_status = tr.status;
        return out;
    }
    const td = await tr.json().catch(() => ({}));
    out.token_status = 200;
    out.token = td.token || "";
    return out;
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
                        }
                    )
            return
        if clean in seen:
            return
        if re.fullmatch(r"/api/browser-activity/actions/[A-Za-z0-9._:-]{1,128}/snapshot", clean):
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
                }
            )
        elif re.fullmatch(r"/api/computer/previews/[A-Za-z0-9._:-]{1,128}/[0-9a-fA-F]{16,128}", clean):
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

            # Highest priority: official latest_screenshot object from /api/computer/context
            latest_shot = item.get("latest_screenshot")
            if isinstance(latest_shot, dict):
                shot_url = latest_shot.get("url")
                shot_sha = str(latest_shot.get("sha256") or "").strip().lower()
                shot_aid = str(latest_shot.get("action_id") or "").strip()
                if isinstance(shot_url, str):
                    _consider(
                        shot_url,
                        task_id=tid,
                        task_session_id=tsid,
                        artifact_id=shot_aid,
                        kind="browser_latest_screenshot",
                        expected_sha256=shot_sha,
                        page_title=page_title,
                        domain=domain,
                    )

            for key in ("preview_url", "snapshot_url", "screenshot_url", "url"):
                val = item.get(key)
                if isinstance(val, str):
                    _consider(val, task_id=tid, task_session_id=tsid, page_title=page_title, domain=domain)
            sha = str(item.get("preview_sha256") or item.get("sha256") or "").strip()
            if tid and sha and re.fullmatch(r"[0-9a-fA-F]{16,128}", sha):
                _consider(
                    f"/api/computer/previews/{tid}/{sha}",
                    task_id=tid,
                    task_session_id=tsid,
                    artifact_id=sha[:32],
                    expected_sha256=sha.lower(),
                    page_title=page_title,
                    domain=domain,
                )
            aid = str(item.get("latest_action_id") or item.get("action_id") or "").strip()
            if aid and _SAFE_ID_RE.fullmatch(aid):
                _consider(
                    f"/api/browser-activity/actions/{aid}/snapshot",
                    task_id=tid,
                    task_session_id=tsid,
                    artifact_id=aid,
                    page_title=page_title,
                    domain=domain,
                )

    return candidates


def select_preview_candidates(
    candidates: list[dict[str, str]],
    *,
    task_id: str | None = None,
    session_id: str | None = None,
) -> tuple[list[dict[str, str]], str | None, list[str]]:
    """Strictly select preview candidates without silently falling back to another task."""
    available_tasks = list(
        dict.fromkeys(str(c.get("task_id") or "") for c in candidates if c.get("task_id"))
    )
    if task_id:
        matched = [c for c in candidates if c.get("task_id") == task_id]
        if not matched:
            return [], "task_not_found", available_tasks
        return matched, None, [task_id]

    if not candidates:
        return [], "no_active_browser_task", []

    filtered = candidates
    if session_id:
        sess_matched = [
            c for c in candidates
            if c.get("task_session_id") and c.get("task_session_id") == session_id
        ]
        if sess_matched:
            filtered = sess_matched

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
                args=["--window-size=1280,800"],
                no_viewport=True,
            )
            try:
                page = ctx.pages[0]
                resp = await page.goto("https://muse.ai/robots.txt", timeout=15000)
                if not resp or not resp.ok:
                    return {"ok": False, "code": "session_error"}
                data = await page.evaluate(_FETCH_SESSION_AND_TOKEN_JS, need_token)
                await page.goto("about:blank")
            finally:
                await ctx.close()

    status = int(data.get("status", 0))
    if status in (0, 401):
        return {"ok": False, "code": "needs_login"}
    if status == 403:
        return {"ok": False, "code": "access_denied"}
    if status != 200:
        return {"ok": False, "code": f"http_{status}"}

    vm_id = str(data.get("vm_id") or "")
    if not vm_id or hashlib.sha256(vm_id.encode("utf-8")).hexdigest() != expected_sha256:
        return {"ok": False, "code": "vm_mismatch"}

    if need_token and not data.get("token"):
        return {"ok": False, "code": f"token_http_{data.get('token_status', 0)}"}

    return {
        "ok": True,
        "vm_id": vm_id,
        "vm_name": str(data.get("vm_name") or ""),
        "vm_state": str(data.get("vm_state") or "UNKNOWN"),
        "token": str(data.get("token") or ""),
    }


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


async def _close_noise_session(stop: asyncio.Event, runner: asyncio.Task) -> None:
    stop.set()
    runner.cancel()
    try:
        await runner
    except BaseException:
        pass


async def _stream_binary_media(session: Any, path: str, *, max_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES) -> tuple[int, bytes]:
    chunks: list[bytes] = []
    total = 0
    async with session.stream_http("GET", path, max_buffer_bytes=max_bytes + 4096) as stream:
        status = int(getattr(stream, "status", 0) or 0)
        if status != 200:
            return status, b""
        async for chunk in stream:
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise ArtifactError("streamed media exceeded byte limit")
            chunks.append(chunk)
    return status, b"".join(chunks)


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
        res = await session.request("GET", "/approvals", timeout=12.0, service="sentinel")
        status = int(res.get("status", 0) or 0)
        if status != 200:
            return {"ok": False, "code": f"sentinel_http_{status}"}
        body = res.get("response") or {}
        result = body.get("result") if isinstance(body, dict) and isinstance(body.get("result"), dict) else body
        snap = parse_approvals_snapshot(result if isinstance(result, dict) else {})
        return {
            "ok": True,
            "vm_state": sess_info["vm_state"],
            "schema_version": snap.schema_version,
            "pending": [r.as_safe_dict() for r in snap.pending],
            "recent_count": len(snap.recent),
        }
    finally:
        await _close_noise_session(stop, runner)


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

    from musegadget.noise.envelope import Header

    try:
        session, stop, runner = await _open_noise_session(
            sess_info["vm_id"], sess_info["vm_name"], sess_info["token"]
        )
    except (ConnectionError, TimeoutError):
        return {"ok": False, "outcome": "unknown", "code": "vm_sleeping", "vm_state": sess_info["vm_state"]}
    try:
        encoded_id = urllib.parse.quote(aid, safe="")

        # Pre-submit integrity check: re-fetch the live approval from sentinel
        # and verify it is still pending, matches expected_request_hash, and
        # obeys the payment inline-Allow guardrail before submitting.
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

        payload = json.dumps({"approval_id": aid, "decision": decision}).encode("utf-8")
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
    except Exception as exc:
        return {"ok": False, "outcome": "unknown", "approval_id": aid, "code": type(exc).__name__}
    finally:
        await _close_noise_session(stop, runner)


async def cmd_capture_browser(
    expected_sha256: str,
    *,
    task_id: str | None = None,
    action_id: str | None = None,
    session_id: str | None = None,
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
        candidates: list[dict[str, str]] = []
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
                all_candidates, task_id=task_id, session_id=session_id
            )
            if err_code is not None:
                return {
                    "ok": False,
                    "code": err_code,
                    "vm_state": sess_info["vm_state"],
                    "available_tasks": available_tasks[:10],
                }

        if not candidates:
            return {"ok": False, "code": "no_active_browser_task", "vm_state": sess_info["vm_state"]}

        last_status = 0
        for cand in candidates[:4]:
            st, raw = await _stream_binary_media(session, cand["path"])
            last_status = st
            if st != 200 or not raw:
                continue
            meta = inspect_image_bytes(raw)
            actual_sha = hashlib.sha256(raw).hexdigest()
            expected_sha = str(cand.get("expected_sha256") or "").lower()
            if expected_sha and len(expected_sha) == 64 and actual_sha != expected_sha:
                continue
            return {
                "ok": True,
                "artifact_id": cand["artifact_id"],
                "task_id": cand["task_id"],
                "task_session_id": cand.get("task_session_id", ""),
                "source_kind": cand["kind"],
                "domain": cand.get("domain", ""),
                "page_title": cand.get("page_title", ""),
                "mime": meta.mime,
                "width": meta.width,
                "height": meta.height,
                "byte_size": len(raw),
                "sha256": actual_sha,
                "image_b64": base64.b64encode(raw).decode("ascii"),
            }
        return {"ok": False, "code": f"snapshot_unavailable_http_{last_status}"}
    finally:
        await _close_noise_session(stop, runner)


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
