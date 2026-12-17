"""Stdlib-only gateway bridge to the isolated ``muse_web_control.py`` worker.

Spawns ``muse_web_control.py`` as the per-account unprivileged OS user
(``muse-wake-<account>``) with zero gateway secrets in the child environment,
bounded stdout, and hard timeouts.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import signal
from pathlib import Path
from typing import Any

from muse_artifacts import ArtifactError, ArtifactRecord, ArtifactStore
from muse_native_approvals import ALLOWED_NATIVE_DECISIONS

log = logging.getLogger("tg_muse_gateway.web_bridge")

_PROFILE_USER_RE = re.compile(r"^muse-wake-[a-z0-9-]+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# Must start with an alphanumeric character (never '-' or '.') to prevent argparse
# flag injection or path traversal across the worker CLI boundary.
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def _is_safe_id(value: str | None) -> bool:
    s = str(value or "")
    return bool(_SAFE_ID_RE.fullmatch(s)) and ".." not in s
DEFAULT_WORKER_PYTHON = "/opt/muse-web-wake/venv/bin/python"
DEFAULT_MUSEGADGET_VENV_LIB = "/opt/musegadget/venv/lib"
MAX_WORKER_STDOUT_BYTES = 16 * 1024 * 1024


def _resolve_worker_python(worker_python: str | None = None) -> str:
    chosen = (worker_python or os.environ.get("MUSE_WEB_CONTROL_PYTHON") or DEFAULT_WORKER_PYTHON).strip()
    return chosen or DEFAULT_WORKER_PYTHON


def _discover_extra_pythonpath(extra_pythonpath: str | None = None) -> str:
    """Build worker PYTHONPATH without coupling to unrelated channel venvs.

    The isolated Web Control venv (``requirements-web-control.txt``) owns
    ``playwright``, ``cryptography``, and ``websockets``. Only the official
    ``musegadget`` SDK site-packages (for ``musegadget.noise`` / ``LinkSession``)
    and any explicitly configured extra paths are added.
    """
    paths: list[str] = [str(Path(__file__).resolve().parent)]
    env_extra = extra_pythonpath if extra_pythonpath is not None else os.environ.get("MUSE_WEB_CONTROL_EXTRA_PYTHONPATH", "")
    for raw_entry in str(env_extra or "").split(os.pathsep):
        entry = raw_entry.strip()
        if entry and entry not in paths and Path(entry).is_dir():
            paths.append(entry)

    sdk_lib = Path(os.environ.get("MUSEGADGET_VENV_LIB", DEFAULT_MUSEGADGET_VENV_LIB))
    if sdk_lib.is_dir():
        for sp in sorted(sdk_lib.glob("python*/site-packages")):
            s = str(sp)
            if s not in paths and sp.is_dir():
                paths.append(s)
    return os.pathsep.join(paths)


def _validate_worker_identity(user: str, expected_sha256: str) -> tuple[int, int, str]:
    import pwd

    if not _PROFILE_USER_RE.fullmatch(str(user or "")) or not _SHA256_RE.fullmatch(str(expected_sha256 or "")):
        raise ValueError("invalid Web control binding")
    target = pwd.getpwnam(user)
    if not target.pw_uid or not target.pw_gid or target.pw_dir != "/var/lib/" + user:
        raise ValueError("unsafe Web control identity")
    return target.pw_uid, target.pw_gid, target.pw_dir


async def _run_worker(
    *,
    account: str,
    user: str,
    expected_sha256: str,
    args: list[str],
    timeout_sec: float = 40.0,
    worker_python: str | None = None,
    extra_pythonpath: str | None = None,
) -> dict[str, Any]:
    uid, gid, home_dir = _validate_worker_identity(user, expected_sha256)
    script_path = str(Path(__file__).resolve().with_name("muse_web_control.py"))
    env = {
        "HOME": home_dir,
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONPATH": _discover_extra_pythonpath(extra_pythonpath),
    }
    proc = await asyncio.create_subprocess_exec(
        _resolve_worker_python(worker_python),
        "-s",
        script_path,
        *args,
        user=uid,
        group=gid,
        extra_groups=[],
        umask=0o077,
        cwd=home_dir,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert proc.stdout is not None
        chunks: list[bytes] = []
        total = 0
        deadline = asyncio.get_running_loop().time() + timeout_sec
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            chunk = await asyncio.wait_for(proc.stdout.read(65536), timeout=remaining)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_WORKER_STDOUT_BYTES:
                return {"ok": False, "outcome": "unknown", "code": "stdout_overflow"}
            chunks.append(chunk)
        await asyncio.wait_for(proc.wait(), timeout=5.0)
        raw = b"".join(chunks)
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            return {"ok": False, "outcome": "unknown", "code": f"empty_exit_{proc.returncode}"}
        # Parse the last JSON line emitted by the worker
        last_line = text.splitlines()[-1]
        parsed = json.loads(last_line)
        if not isinstance(parsed, dict):
            return {"ok": False, "outcome": "unknown", "code": "invalid_json_type"}
        return parsed
    except asyncio.TimeoutError:
        log.warning("[%s] Web control worker timed out (%s)", account, args[0] if args else "")
        return {"ok": False, "outcome": "unknown", "code": "timeout"}
    except (ValueError, json.JSONDecodeError):
        return {"ok": False, "outcome": "unknown", "code": "malformed_json"}
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                await proc.wait()


async def list_native_approvals(
    account: str,
    user: str,
    expected_sha256: str,
    *,
    timeout_sec: float = 35.0,
    worker_python: str | None = None,
) -> dict[str, Any]:
    return await _run_worker(
        account=account,
        user=user,
        expected_sha256=expected_sha256,
        args=["list-approvals", expected_sha256],
        timeout_sec=timeout_sec,
        worker_python=worker_python,
    )


async def submit_native_approval(
    account: str,
    user: str,
    expected_sha256: str,
    approval_id: str,
    decision: str,
    *,
    expected_request_hash: str | None = None,
    timeout_sec: float = 40.0,
    worker_python: str | None = None,
) -> dict[str, Any]:
    if not _is_safe_id(approval_id):
        return {"ok": False, "outcome": "rejected", "code": "invalid_approval_id"}
    if decision not in ALLOWED_NATIVE_DECISIONS:
        return {"ok": False, "outcome": "rejected", "code": "invalid_decision"}
    args = ["decide-approval", expected_sha256, approval_id, decision]
    if expected_request_hash:
        if not re.fullmatch(r"[0-9a-f]{16,64}", str(expected_request_hash)):
            return {"ok": False, "outcome": "rejected", "code": "invalid_request_hash"}
        args.extend(["--expected-hash", str(expected_request_hash)])
    res = await _run_worker(
        account=account,
        user=user,
        expected_sha256=expected_sha256,
        args=args,
        timeout_sec=timeout_sec,
        worker_python=worker_python,
    )
    if "outcome" not in res:
        res["outcome"] = "unknown"
    return res


async def capture_browser_screenshot(
    account: str,
    user: str,
    expected_sha256: str,
    *,
    artifact_store: ArtifactStore,
    channel: str,
    turn_id: str,
    session_id: str | None = None,
    task_id: str | None = None,
    action_id: str | None = None,
    if_none_match_sha256: str | None = None,
    include_task_lease: bool = False,
    allow_default_fallback: bool = False,
    timeout_sec: float = 45.0,
    worker_python: str | None = None,
) -> tuple[ArtifactRecord | None, dict[str, Any]]:
    args = ["capture-browser", expected_sha256]
    if task_id:
        if not _is_safe_id(task_id):
            return None, {"ok": False, "code": "invalid_task_id"}
        args.extend(["--task-id", task_id])
    if action_id:
        if not _is_safe_id(action_id):
            return None, {"ok": False, "code": "invalid_action_id"}
        args.extend(["--action-id", action_id])
    if session_id and _is_safe_id(str(session_id)):
        args.extend(["--session-id", str(session_id)])
    if if_none_match_sha256:
        digest = str(if_none_match_sha256).strip().lower()
        if _SHA256_RE.fullmatch(digest):
            args.extend(["--if-none-match-sha256", digest])
    if include_task_lease:
        args.append("--include-task-lease")
    if allow_default_fallback:
        args.append("--allow-default-session-fallback")

    res = await _run_worker(
        account=account,
        user=user,
        expected_sha256=expected_sha256,
        args=args,
        timeout_sec=timeout_sec,
        worker_python=worker_python,
    )
    if not res.get("ok"):
        return None, {k: v for k, v in res.items() if k != "image_b64"}
    if res.get("unchanged"):
        res.pop("image_b64", None)
        return None, res

    b64 = res.pop("image_b64", "")
    if not isinstance(b64, str) or not b64:
        return None, {"ok": False, "code": "missing_image_bytes"}
    try:
        raw = base64.b64decode(b64, validate=True)
    except ValueError:
        return None, {"ok": False, "code": "invalid_image_b64"}

    expected_digest = str(res.get("sha256") or "").lower()
    # Bind the artifact to the authoritative Muse task_session_id returned by
    # /api/computer/context rather than assuming the caller's Telegram session.
    authoritative_session = str(res.get("task_session_id") or "").strip() or None
    try:
        record = artifact_store.ingest_image_bytes(
            raw,
            account=account,
            channel=channel,
            turn_id=turn_id,
            session_id=authoritative_session,
            native_artifact_id=str(res.get("artifact_id") or "browser"),
            kind=str(res.get("source_kind") or "browser_screenshot"),
        )
    except ArtifactError as exc:
        return None, {"ok": False, "code": "artifact_rejected", "detail": str(exc)}

    if expected_digest and record.sha256 != expected_digest:
        return None, {"ok": False, "code": "sha256_mismatch"}
    return record, res
