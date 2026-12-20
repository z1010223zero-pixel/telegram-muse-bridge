"""Stdlib-only gateway bridge to the isolated ``muse_web_control.py`` worker.

Spawns ``muse_web_control.py`` as the per-account unprivileged OS user
(``muse-wake-<account>``) with zero gateway secrets in the child environment,
bounded stdout, and hard timeouts.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import signal
import weakref
from pathlib import Path
from typing import Any

from muse_artifacts import ArtifactError, ArtifactRecord, ArtifactStore
from muse_delivery import validate_workspace_sandbox_path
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
_WEB_CONTROL_SCRIPT = Path(__file__).resolve().with_name("muse_web_control.py")


class _StdoutOverflowError(Exception):
    """Raised when a worker emits a line exceeding MAX_WORKER_STDOUT_BYTES."""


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
    script_path = str(_WEB_CONTROL_SCRIPT)
    env = {
        "HOME": home_dir,
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONPATH": _discover_extra_pythonpath(extra_pythonpath),
    }
    import profile_transport
    if profile_transport.isolated():
        proc = await profile_transport.launch(user, args, interactive=False)
    else:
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


def _ingest_capture_result(
    res: dict[str, Any],
    *,
    artifact_store: ArtifactStore,
    account: str,
    channel: str,
    turn_id: str,
) -> tuple[ArtifactRecord | None, dict[str, Any]]:
    meta = dict(res)
    if not meta.get("ok"):
        meta.pop("image_b64", None)
        return None, meta
    if meta.get("unchanged"):
        meta.pop("image_b64", None)
        return None, meta

    b64 = meta.pop("image_b64", "")
    if not isinstance(b64, str) or not b64:
        return None, {"ok": False, "code": "missing_image_bytes"}
    try:
        raw = base64.b64decode(b64, validate=True)
    except ValueError:
        return None, {"ok": False, "code": "invalid_image_b64"}

    expected_digest = str(meta.get("sha256") or "").lower()
    # Bind the artifact to the authoritative Muse task_session_id returned by
    # /api/computer/context rather than assuming the caller's Telegram session.
    authoritative_session = str(meta.get("task_session_id") or "").strip() or None
    try:
        record = artifact_store.ingest_image_bytes(
            raw,
            account=account,
            channel=channel,
            turn_id=turn_id,
            session_id=authoritative_session,
            native_artifact_id=str(meta.get("artifact_id") or "browser"),
            kind=str(meta.get("source_kind") or "browser_screenshot"),
        )
    except ArtifactError as exc:
        return None, {"ok": False, "code": "artifact_rejected", "detail": str(exc)}

    if expected_digest and record.sha256 != expected_digest:
        return None, {"ok": False, "code": "sha256_mismatch"}
    return record, meta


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
    return _ingest_capture_result(
        res,
        artifact_store=artifact_store,
        account=account,
        channel=channel,
        turn_id=turn_id,
    )


class BrowserWatchSession:
    """Persistent NDJSON streaming handle to a single ``watch-browser`` worker."""

    def __init__(
        self,
        *,
        account: str,
        proc: asyncio.subprocess.Process,
        init_meta: dict[str, Any] | None = None,
    ) -> None:
        self.account = account
        self._proc = proc
        self.init_meta: dict[str, Any] = dict(init_meta or {})
        self._lock = asyncio.Lock()
        self._stdout_buf = bytearray()
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed or self._proc.returncode is not None

    async def __aenter__(self) -> "BrowserWatchSession":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def _signal_process_group(self, sig: int) -> None:
        proc = self._proc
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            if proc.returncode is not None:
                return
            try:
                if sig == signal.SIGKILL:
                    proc.kill()
                else:
                    proc.terminate()
            except ProcessLookupError:
                pass

    async def _read_json_line(self, timeout_sec: float) -> dict[str, Any]:
        assert self._proc.stdout is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.05, float(timeout_sec))
        while True:
            nl_idx = self._stdout_buf.find(b"\n")
            if nl_idx != -1:
                if nl_idx > MAX_WORKER_STDOUT_BYTES:
                    raise _StdoutOverflowError()
                raw_line = bytes(self._stdout_buf[:nl_idx])
                del self._stdout_buf[: nl_idx + 1]
                text = raw_line.decode("utf-8", "replace").strip()
                if not text:
                    return {"ok": False, "code": "malformed_json"}
                try:
                    parsed = json.loads(text)
                except (ValueError, json.JSONDecodeError):
                    return {"ok": False, "code": "malformed_json"}
                if not isinstance(parsed, dict):
                    return {"ok": False, "code": "invalid_json_type"}
                return parsed
            if len(self._stdout_buf) > MAX_WORKER_STDOUT_BYTES:
                raise _StdoutOverflowError()
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            chunk = await asyncio.wait_for(self._proc.stdout.read(65536), timeout=remaining)
            if not chunk:
                if self._stdout_buf:
                    if len(self._stdout_buf) > MAX_WORKER_STDOUT_BYTES:
                        raise _StdoutOverflowError()
                    raw_line = bytes(self._stdout_buf)
                    self._stdout_buf.clear()
                    text = raw_line.decode("utf-8", "replace").strip()
                    if text:
                        try:
                            parsed = json.loads(text)
                        except (ValueError, json.JSONDecodeError):
                            return {"ok": False, "code": "malformed_json"}
                        if not isinstance(parsed, dict):
                            return {"ok": False, "code": "invalid_json_type"}
                        return parsed
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
                rc = self._proc.returncode
                return {"ok": False, "code": f"empty_exit_{rc}", "fatal": True}
            self._stdout_buf.extend(chunk)

    async def capture(
        self,
        *,
        artifact_store: ArtifactStore,
        channel: str,
        turn_id: str,
        session_id: str | None = None,
        task_id: str | None = None,
        action_id: str | None = None,
        if_none_match_sha256: str | None = None,
        include_task_lease: bool = True,
        allow_default_fallback: bool = False,
        timeout_sec: float = 20.0,
    ) -> tuple[ArtifactRecord | None, dict[str, Any]]:
        async with self._lock:
            if self.closed:
                self._closed = True
                return None, {"ok": False, "code": "session_closed", "fatal": True}

            if task_id and not _is_safe_id(task_id):
                return None, {"ok": False, "code": "invalid_task_id"}
            if action_id and not _is_safe_id(action_id):
                return None, {"ok": False, "code": "invalid_action_id"}
            if session_id and not _is_safe_id(str(session_id)):
                return None, {"ok": False, "code": "invalid_session_id"}
            digest = ""
            if if_none_match_sha256:
                digest = str(if_none_match_sha256).strip().lower()
                if not _SHA256_RE.fullmatch(digest):
                    return None, {"ok": False, "code": "invalid_sha256"}

            req: dict[str, Any] = {
                "cmd": "capture",
                "include_task_lease": bool(include_task_lease),
                "allow_default_fallback": bool(allow_default_fallback),
            }
            if task_id:
                req["task_id"] = task_id
            if action_id:
                req["action_id"] = action_id
            if session_id:
                req["session_id"] = str(session_id)
            if digest:
                req["if_none_match_sha256"] = digest

            assert self._proc.stdin is not None
            try:
                try:
                    self._proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
                    await asyncio.wait_for(self._proc.stdin.drain(), timeout=min(5.0, float(timeout_sec)))
                except asyncio.TimeoutError:
                    await self.close()
                    return None, {"ok": False, "code": "timeout", "fatal": True}
                except (BrokenPipeError, ConnectionResetError, OSError):
                    await self.close()
                    return None, {"ok": False, "code": "session_closed", "fatal": True}

                try:
                    res = await self._read_json_line(timeout_sec)
                except asyncio.TimeoutError:
                    log.warning("[%s] Web control watch capture timed out", self.account)
                    await self.close()
                    return None, {"ok": False, "code": "timeout", "fatal": True}
                except _StdoutOverflowError:
                    log.warning("[%s] Web control watch stdout exceeded limit", self.account)
                    await self.close()
                    return None, {"ok": False, "code": "stdout_overflow", "fatal": True}
            except BaseException:
                await self.close()
                raise

            code = str(res.get("code") or "")
            if (
                res.get("fatal")
                or res.get("type") == "stopped"
                or code.startswith("empty_exit_")
                or code in ("malformed_json", "invalid_json_type")
            ):
                await self.close()
                if res.get("type") == "stopped":
                    return None, {
                        "ok": False,
                        "code": "session_closed",
                        "reason": str(res.get("reason") or ""),
                        "fatal": True,
                    }
                clean = {k: v for k, v in res.items() if k != "image_b64"}
                clean["fatal"] = True
                return None, clean

            return _ingest_capture_result(
                res,
                artifact_store=artifact_store,
                account=self.account,
                channel=channel,
                turn_id=turn_id,
            )

    async def close(self) -> None:
        self._closed = True
        proc = self._proc
        if proc.returncode is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            return

        cancelled = False
        try:
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.write(b'{"cmd":"stop"}\n')
                    await asyncio.wait_for(proc.stdin.drain(), timeout=1.0)
                except (BrokenPipeError, ConnectionResetError, OSError, asyncio.TimeoutError):
                    pass
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            cancelled = True
        finally:
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if proc.returncode is None:
                self._signal_process_group(signal.SIGTERM)
                try:
                    await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=3.0)
                except asyncio.TimeoutError:
                    pass
                except asyncio.CancelledError:
                    cancelled = True
            if proc.returncode is None:
                self._signal_process_group(signal.SIGKILL)
                try:
                    await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=3.0)
                except asyncio.TimeoutError:
                    pass
                except asyncio.CancelledError:
                    cancelled = True

        if cancelled:
            raise asyncio.CancelledError


async def open_browser_watch_session(
    account: str,
    user: str,
    expected_sha256: str,
    *,
    max_duration_sec: float = 120.0,
    idle_timeout_sec: float = 45.0,
    startup_timeout_sec: float = 40.0,
    worker_python: str | None = None,
    extra_pythonpath: str | None = None,
) -> tuple[BrowserWatchSession | None, dict[str, Any]]:
    uid, gid, home_dir = _validate_worker_identity(user, expected_sha256)
    script_path = str(_WEB_CONTROL_SCRIPT)
    env = {
        "HOME": home_dir,
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONPATH": _discover_extra_pythonpath(extra_pythonpath),
    }
    max_dur = max(5, min(180, int(round(float(max_duration_sec)))))
    idle_to = max(5, min(120, int(round(float(idle_timeout_sec)))))
    args = [
        "watch-browser",
        expected_sha256,
        "--max-duration-sec",
        str(max_dur),
        "--idle-timeout-sec",
        str(idle_to),
    ]
    import profile_transport
    if profile_transport.isolated():
        proc = await profile_transport.launch(user, args, interactive=True)
    else:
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
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    session = BrowserWatchSession(account=account, proc=proc)
    try:
        handshake = await session._read_json_line(startup_timeout_sec)
        if handshake.get("ok") and handshake.get("type") == "ready":
            session.init_meta = dict(handshake)
            return session, handshake
        await session.close()
        if handshake.get("ok"):
            return None, {"ok": False, "code": "malformed_json"}
        clean = {k: v for k, v in handshake.items() if k != "image_b64"}
        return None, clean
    except asyncio.TimeoutError:
        log.warning("[%s] Web control watch worker startup timed out", account)
        await session.close()
        return None, {"ok": False, "code": "timeout"}
    except _StdoutOverflowError:
        log.warning("[%s] Web control watch worker handshake exceeded stdout limit", account)
        await session.close()
        return None, {"ok": False, "code": "stdout_overflow"}
    except BaseException:
        await session.close()
        raise


DEFAULT_WORKSPACE_FILE_MAX_BYTES = 20 * 1024 * 1024
HARD_WORKSPACE_FILE_MAX_BYTES = 50 * 1024 * 1024
_MAX_FRAMED_HEADER_BYTES = 64 * 1024


_PROFILE_FETCH_SEMAPHORES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Semaphore]]" = (
    weakref.WeakKeyDictionary()
)


def _profile_fetch_semaphore(profile_user: str) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    per_loop = _PROFILE_FETCH_SEMAPHORES.get(loop)
    if per_loop is None:
        per_loop = {}
        _PROFILE_FETCH_SEMAPHORES[loop] = per_loop
    sem = per_loop.get(profile_user)
    if sem is None:
        sem = asyncio.Semaphore(1)
        per_loop[profile_user] = sem
    return sem


async def fetch_workspace_file(
    account: str,
    user: str,
    expected_sha256: str,
    sandbox_path: str,
    *,
    max_bytes: int = DEFAULT_WORKSPACE_FILE_MAX_BYTES,
    timeout_sec: float = 120.0,
    worker_python: str | None = None,
    extra_pythonpath: str | None = None,
    busy_retries: int = 3,
) -> tuple[bytes | None, dict[str, Any]]:
    """Fetch an allowlisted ``sandbox://workspace/...`` file via the isolated Noise worker.

    Serializes fetches per profile user via an in-process semaphore and retries
    transient ``profile_busy`` lock contention with bounded backoff so concurrent
    media items or ``/screen``/``/watch`` calls do not drop attachments.
    """
    try:
        norm_path, _http_path, _filename = validate_workspace_sandbox_path(sandbox_path)
    except ValueError:
        return None, {"ok": False, "code": "invalid_workspace_path"}

    sem = _profile_fetch_semaphore(user)
    retry_delays = (0.5, 1.5, 3.0)
    max_attempts = 1 + max(0, min(int(busy_retries), len(retry_delays)))
    last_meta: dict[str, Any] = {"ok": False, "code": "unavailable"}

    for attempt in range(max_attempts):
        async with sem:
            data, meta = await _fetch_workspace_file_once(
                account,
                user,
                expected_sha256,
                norm_path,
                max_bytes=max_bytes,
                timeout_sec=timeout_sec,
                worker_python=worker_python,
                extra_pythonpath=extra_pythonpath,
            )
        if data is not None:
            return data, meta
        last_meta = meta
        if str(meta.get("code") or "") == "profile_busy" and attempt + 1 < max_attempts:
            await asyncio.sleep(retry_delays[attempt])
            continue
        return None, meta
    return None, last_meta


async def _fetch_workspace_file_once(
    account: str,
    user: str,
    expected_sha256: str,
    norm_path: str,
    *,
    max_bytes: int = DEFAULT_WORKSPACE_FILE_MAX_BYTES,
    timeout_sec: float = 120.0,
    worker_python: str | None = None,
    extra_pythonpath: str | None = None,
) -> tuple[bytes | None, dict[str, Any]]:
    cap = max(1024, min(HARD_WORKSPACE_FILE_MAX_BYTES, int(max_bytes)))
    uid, gid, home_dir = _validate_worker_identity(user, expected_sha256)
    script_path = str(_WEB_CONTROL_SCRIPT)
    env = {
        "HOME": home_dir,
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONPATH": _discover_extra_pythonpath(extra_pythonpath),
    }
    args = [
        "fetch-workspace-file",
        expected_sha256,
        norm_path,
        "--max-bytes",
        str(cap),
    ]
    import profile_transport
    if profile_transport.isolated():
        proc = await profile_transport.launch(user, args, interactive=False)
    else:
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
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout_sec)
        header_buf = bytearray()
        body_buf = bytearray()

        # 1. Read the single newline-terminated JSON header line
        while True:
            nl = header_buf.find(b"\n")
            if nl >= 0:
                raw_header = bytes(header_buf[:nl])
                leftover = bytes(header_buf[nl + 1:])
                if leftover:
                    body_buf.extend(leftover)
                break
            if len(header_buf) > _MAX_FRAMED_HEADER_BYTES:
                return None, {"ok": False, "code": "header_overflow"}
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            chunk = await asyncio.wait_for(proc.stdout.read(65536), timeout=remaining)
            if not chunk:
                raw_header = bytes(header_buf)
                break
            header_buf.extend(chunk)

        text = raw_header.decode("utf-8", "replace").strip()
        if not text:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
            return None, {"ok": False, "code": f"empty_exit_{proc.returncode}"}
        try:
            meta = json.loads(text)
        except (ValueError, json.JSONDecodeError):
            return None, {"ok": False, "code": "malformed_json"}
        if not isinstance(meta, dict):
            return None, {"ok": False, "code": "invalid_json_type"}
        if not meta.get("ok"):
            return None, meta

        raw_len = meta.get("byte_len")
        if isinstance(raw_len, bool):
            return None, {"ok": False, "code": "invalid_file_metadata"}
        try:
            expected_len = int(raw_len or 0)
        except (TypeError, ValueError):
            return None, {"ok": False, "code": "invalid_file_metadata"}
        expected_digest = str(meta.get("sha256") or "").strip().lower()
        if expected_len <= 0 or expected_len > cap or not _SHA256_RE.fullmatch(expected_digest):
            return None, {"ok": False, "code": "invalid_file_metadata"}

        # 2. Read exact expected_len raw bytes
        while len(body_buf) < expected_len:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            need = min(65536, expected_len - len(body_buf))
            chunk = await asyncio.wait_for(proc.stdout.read(need), timeout=remaining)
            if not chunk:
                break
            body_buf.extend(chunk)

        if len(body_buf) != expected_len:
            return None, {"ok": False, "code": "truncated_stream"}

        data = bytes(body_buf)
        if hashlib.sha256(data).hexdigest() != expected_digest:
            return None, {"ok": False, "code": "sha256_mismatch"}

        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pass
        return data, meta
    except asyncio.TimeoutError:
        log.warning("[%s] Web control workspace file fetch timed out", account)
        return None, {"ok": False, "code": "timeout"}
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
                await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass


async def fetch_workspace_files(
    account: str,
    user: str,
    expected_sha256: str,
    sandbox_paths: list[str] | tuple[str, ...],
    *,
    on_file: Any,
    max_bytes: int = DEFAULT_WORKSPACE_FILE_MAX_BYTES,
    per_file_timeout_sec: float = 120.0,
    worker_python: str | None = None,
    extra_pythonpath: str | None = None,
    busy_retries: int = 3,
    is_cancelled: Any = None,
) -> dict[str, Any]:
    """Fetch a batch of ``sandbox://workspace/...`` files using ONE worker & Chrome session.

    Invokes ``await on_file(orig_idx, data, meta)`` immediately as each framed record
    arrives and discards ``data`` before reading the next record, keeping memory bounded
    to a single file. Retries ``profile_busy`` only when reported before any file in
    the batch has been delivered.
    """
    valid_entries: list[tuple[int, str]] = []
    invalid_indices: list[int] = []
    for orig_idx, raw_path in enumerate(sandbox_paths):
        try:
            norm_path, _http_path, _filename = validate_workspace_sandbox_path(raw_path)
            valid_entries.append((orig_idx, norm_path))
        except ValueError:
            invalid_indices.append(orig_idx)

    delivered = 0
    failed = 0
    for inv_idx in invalid_indices:
        if callable(is_cancelled) and is_cancelled():
            return {"ok": False, "cancelled": True, "delivered": delivered, "failed": failed}
        await on_file(inv_idx, None, {"ok": False, "code": "invalid_workspace_path"})
        failed += 1

    if not valid_entries:
        return {"ok": False, "delivered": delivered, "failed": failed}

    sem = _profile_fetch_semaphore(user)
    retry_delays = (0.5, 1.5, 3.0)
    max_attempts = 1 + max(0, min(int(busy_retries), len(retry_delays)))

    for attempt in range(max_attempts):
        if callable(is_cancelled) and is_cancelled():
            return {"ok": False, "cancelled": True, "delivered": delivered, "failed": failed}
        async with sem:
            res = await _fetch_workspace_files_once(
                account,
                user,
                expected_sha256,
                valid_entries,
                on_file=on_file,
                max_bytes=max_bytes,
                per_file_timeout_sec=per_file_timeout_sec,
                worker_python=worker_python,
                extra_pythonpath=extra_pythonpath,
                allow_busy_retry=(attempt + 1 < max_attempts),
                is_cancelled=is_cancelled,
            )
        if res.get("retry_busy") and attempt + 1 < max_attempts:
            await asyncio.sleep(retry_delays[attempt])
            continue
        delivered += int(res.get("delivered", 0))
        failed += int(res.get("failed", 0))
        out = {
            "ok": delivered > 0 and not res.get("cancelled"),
            "delivered": delivered,
            "failed": failed,
        }
        if res.get("cancelled"):
            out["cancelled"] = True
        if res.get("session_error"):
            out["session_error"] = True
            out["code"] = res.get("code", "unavailable")
        return out

    return {"ok": False, "delivered": delivered, "failed": failed}


async def _fetch_workspace_files_once(
    account: str,
    user: str,
    expected_sha256: str,
    valid_entries: list[tuple[int, str]],
    *,
    on_file: Any,
    max_bytes: int = DEFAULT_WORKSPACE_FILE_MAX_BYTES,
    per_file_timeout_sec: float = 120.0,
    worker_python: str | None = None,
    extra_pythonpath: str | None = None,
    allow_busy_retry: bool = False,
    is_cancelled: Any = None,
) -> dict[str, Any]:
    cap = max(1024, min(HARD_WORKSPACE_FILE_MAX_BYTES, int(max_bytes)))
    uid, gid, home_dir = _validate_worker_identity(user, expected_sha256)
    script_path = str(_WEB_CONTROL_SCRIPT)
    env = {
        "HOME": home_dir,
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONPATH": _discover_extra_pythonpath(extra_pythonpath),
    }
    args = [
        "fetch-workspace-files",
        expected_sha256,
        "--max-bytes",
        str(cap),
        *[norm_path for _orig_idx, norm_path in valid_entries],
    ]
    import profile_transport
    if profile_transport.isolated():
        proc = await profile_transport.launch(user, args, interactive=False)
    else:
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

    delivered = 0
    failed = 0
    leftover = bytearray()
    emitted_count = 0

    async def _fail_remaining(meta: dict[str, Any]) -> None:
        nonlocal failed, emitted_count
        while emitted_count < len(valid_entries):
            if callable(is_cancelled) and is_cancelled():
                return
            rem_orig_idx, _ = valid_entries[emitted_count]
            emitted_count += 1
            await on_file(rem_orig_idx, None, meta)
            failed += 1

    try:
        assert proc.stdout is not None
        loop = asyncio.get_running_loop()

        while emitted_count < len(valid_entries):
            if callable(is_cancelled) and is_cancelled():
                return {
                    "delivered": delivered,
                    "failed": failed,
                    "cancelled": True,
                    "retry_busy": False,
                }
            file_deadline = loop.time() + float(per_file_timeout_sec)
            header_buf = bytearray(leftover)
            leftover.clear()

            # 1. Read the single newline-terminated JSON header line
            while True:
                nl = header_buf.find(b"\n")
                if nl >= 0:
                    raw_header = bytes(header_buf[:nl])
                    if nl + 1 < len(header_buf):
                        leftover.extend(header_buf[nl + 1:])
                    break
                if len(header_buf) > _MAX_FRAMED_HEADER_BYTES:
                    await _fail_remaining({"ok": False, "session_error": True, "code": "header_overflow"})
                    return {"delivered": delivered, "failed": failed, "session_error": True, "code": "header_overflow"}
                remaining = file_deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                chunk = await asyncio.wait_for(proc.stdout.read(65536), timeout=remaining)
                if not chunk:
                    raw_header = bytes(header_buf)
                    break
                header_buf.extend(chunk)

            text = raw_header.decode("utf-8", "replace").strip()
            if not text:
                if emitted_count == 0:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        pass
                    code = f"empty_exit_{proc.returncode}"
                else:
                    code = "truncated_batch"
                err_meta = {"ok": False, "session_error": True, "code": code}
                await _fail_remaining(err_meta)
                return {"delivered": delivered, "failed": failed, "session_error": True, "code": code}

            try:
                meta = json.loads(text)
            except (ValueError, json.JSONDecodeError):
                err_meta = {"ok": False, "session_error": True, "code": "malformed_json"}
                await _fail_remaining(err_meta)
                return {"delivered": delivered, "failed": failed, "session_error": True, "code": "malformed_json"}
            if not isinstance(meta, dict):
                err_meta = {"ok": False, "session_error": True, "code": "invalid_json_type"}
                await _fail_remaining(err_meta)
                return {"delivered": delivered, "failed": failed, "session_error": True, "code": "invalid_json_type"}

            if meta.get("session_error") and not meta.get("ok"):
                code = str(meta.get("code") or "unavailable")
                if code == "profile_busy" and emitted_count == 0 and allow_busy_retry:
                    return {"delivered": 0, "failed": 0, "retry_busy": True, "code": code}
                await _fail_remaining(meta)
                return {"delivered": delivered, "failed": failed, "session_error": True, "code": code}

            orig_idx, _ = valid_entries[emitted_count]
            if not meta.get("ok"):
                emitted_count += 1
                await on_file(orig_idx, None, meta)
                failed += 1
                continue

            raw_len = meta.get("byte_len")
            if isinstance(raw_len, bool):
                err_meta = {"ok": False, "session_error": True, "code": "invalid_file_metadata"}
                await _fail_remaining(err_meta)
                return {"delivered": delivered, "failed": failed, "session_error": True, "code": "invalid_file_metadata"}
            try:
                expected_len = int(raw_len or 0)
            except (TypeError, ValueError):
                err_meta = {"ok": False, "session_error": True, "code": "invalid_file_metadata"}
                await _fail_remaining(err_meta)
                return {"delivered": delivered, "failed": failed, "session_error": True, "code": "invalid_file_metadata"}
            expected_digest = str(meta.get("sha256") or "").strip().lower()
            if expected_len <= 0 or expected_len > cap or not _SHA256_RE.fullmatch(expected_digest):
                err_meta = {"ok": False, "session_error": True, "code": "invalid_file_metadata"}
                await _fail_remaining(err_meta)
                return {"delivered": delivered, "failed": failed, "session_error": True, "code": "invalid_file_metadata"}

            # 2. Consume exact expected_len raw bytes without over-reading the next header
            take = min(len(leftover), expected_len)
            body_buf = bytearray(leftover[:take])
            if take:
                del leftover[:take]
            while len(body_buf) < expected_len:
                remaining = file_deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                need = min(65536, expected_len - len(body_buf))
                chunk = await asyncio.wait_for(proc.stdout.read(need), timeout=remaining)
                if not chunk:
                    break
                body_buf.extend(chunk)

            if len(body_buf) != expected_len:
                err_meta = {"ok": False, "session_error": True, "code": "truncated_stream"}
                await _fail_remaining(err_meta)
                return {"delivered": delivered, "failed": failed, "session_error": True, "code": "truncated_stream"}

            data = bytes(body_buf)
            del body_buf
            if hashlib.sha256(data).hexdigest() != expected_digest:
                del data
                err_meta = {"ok": False, "session_error": True, "code": "sha256_mismatch"}
                await _fail_remaining(err_meta)
                return {"delivered": delivered, "failed": failed, "session_error": True, "code": "sha256_mismatch"}

            emitted_count += 1
            await on_file(orig_idx, data, meta)
            del data
            delivered += 1

        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pass
        return {"delivered": delivered, "failed": failed, "retry_busy": False}
    except asyncio.TimeoutError:
        log.warning("[%s] Web control batch workspace file fetch timed out", account)
        await _fail_remaining({"ok": False, "session_error": True, "code": "timeout"})
        return {"delivered": delivered, "failed": failed, "session_error": True, "code": "timeout"}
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
                await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
