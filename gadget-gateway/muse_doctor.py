#!/usr/bin/env python3
"""Unified ops diagnostics CLI for Telegram & WeChat Muse Bridge.

Subcommands:
  preflight   Validate environment, configs, file permissions, and optional worker venvs.
  health      Inspect SQLite WAL ledger, leases, credentials, alert states, and live probes.
  stats       Pure local read-only snapshot (zero remote API calls).
  smoke-test  Run preflight + health + optional live smoke check (non-sending by default).

Exit codes (standard monitoring convention):
  0 = OK
  1 = WARN (degraded or optional/unlogged-in component)
  2 = CRIT (broken config, insecure secret permissions, DB corruption, failed probe)

This CLI never prints bot tokens, WeChat credentials, cookies, or raw approval payloads.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from channel_alerts import default_alert_db_path
from muse_delivery import TaskStore
from muse_web_bridge import DEFAULT_WORKER_PYTHON, _discover_extra_pythonpath
from runtime_lease import ACTIVE_TURN_STATUSES, default_lease_db_path
from tg_muse_ondemand_gateway import GatewayConfig, TelegramClient, load_config
from web_control_policy import (
    required_web_wake_profiles,
    tg_web_control_accounts,
    wechat_web_control_accounts,
)

DEFAULT_WECHAT_PYTHON = "/opt/wechat-muse-bridge/venv/bin/python"
DEFAULT_WECHAT_SERVICE_UNIT = "/etc/systemd/system/wechat-muse-bridge.service"
_WEB_CONTROL_SCRIPT = _HERE / "muse_web_control.py"
_PROFILE_USER_RE = re.compile(r"^muse-wake-[a-z0-9-]+$")
_WEB_CONTROL_PROBE_CODE = (
    "import importlib.util, json, sys\n"
    "def _has_spec(name):\n"
    "    try:\n"
    "        return importlib.util.find_spec(name) is not None\n"
    "    except (ModuleNotFoundError, ImportError, ValueError):\n"
    "        return False\n"
    "p = sys.argv[1]\n"
    "with open(p, 'rb') as fh:\n"
    "    fh.read(1)\n"
    "spec = importlib.util.spec_from_file_location('muse_web_control_probe', p)\n"
    "if spec is None or spec.loader is None:\n"
    "    raise ImportError('unable to build module spec')\n"
    "mod = importlib.util.module_from_spec(spec)\n"
    "sys.modules['muse_web_control_probe'] = mod\n"
    "spec.loader.exec_module(mod)\n"
    "print(json.dumps({\n"
    "    'ok': True,\n"
    "    'playwright': _has_spec('playwright'),\n"
    "    'musegadget': _has_spec('musegadget.link_client'),\n"
    "}))\n"
)

EXIT_OK = 0
EXIT_WARN = 1
EXIT_CRIT = 2

_SEVERITY = {"ok": 0, "skip": 0, "warn": 1, "crit": 2}


@dataclass(frozen=True)
class CheckItem:
    name: str
    status: str  # ok | warn | crit | skip
    detail: str
    meta: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
        }
        if self.meta:
            out["meta"] = self.meta
        return out


def _overall_exit_code(items: Sequence[CheckItem]) -> int:
    worst = 0
    for item in items:
        worst = max(worst, _SEVERITY.get(item.status, 2))
    return worst


def _check_private_mode(path: Path, label: str) -> CheckItem:
    if path.is_symlink():
        return CheckItem(label, "crit", f"refusing symlink: {path}")
    if not path.exists():
        return CheckItem(label, "crit", f"file missing: {path}")
    if os.name == "posix":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            return CheckItem(
                label,
                "crit",
                f"insecure permissions {oct(mode)} on {path} (expected 0600)",
            )
        return CheckItem(label, "ok", f"permissions {oct(mode)} ok")
    return CheckItem(label, "ok", "present")


def _effective_worker_python(configured: str | None, worker_python: str) -> Path:
    if configured and worker_python == DEFAULT_WORKER_PYTHON:
        return Path(configured)
    return Path(worker_python)


def _check_wechat_credential_parent_dir(cred_dir: Path) -> CheckItem:
    if cred_dir.is_symlink():
        return CheckItem("wechat.credential_dir", "crit", f"refusing symlink: {cred_dir}")
    if not cred_dir.exists():
        return CheckItem("wechat.credential_dir", "warn", f"directory missing: {cred_dir}")
    if not cred_dir.is_dir():
        return CheckItem("wechat.credential_dir", "crit", f"not a directory: {cred_dir}")
    if os.name == "posix":
        mode = stat.S_IMODE(cred_dir.stat().st_mode)
        if mode & 0o007:
            return CheckItem(
                "wechat.credential_dir",
                "crit",
                f"world-accessible permissions {oct(mode)} on {cred_dir} (expected 0700)",
            )
        if mode & 0o070:
            return CheckItem(
                "wechat.credential_dir",
                "warn",
                f"group-accessible permissions {oct(mode)} on {cred_dir} (recommended 0700)",
            )
        return CheckItem("wechat.credential_dir", "ok", f"permissions {oct(mode)} ok")
    return CheckItem("wechat.credential_dir", "ok", "present")


def _check_wechat_credential_account_dir(acct_dir: Path, label: str) -> CheckItem | None:
    if acct_dir.is_symlink():
        return CheckItem(label, "crit", f"refusing symlink: {acct_dir}")
    if not acct_dir.exists():
        return None
    if not acct_dir.is_dir():
        return CheckItem(label, "crit", f"not a directory: {acct_dir}")
    if os.name == "posix":
        mode = stat.S_IMODE(acct_dir.stat().st_mode)
        if mode & 0o077:
            return CheckItem(
                label,
                "crit",
                f"insecure permissions {oct(mode)} on {acct_dir} (expected 0700)",
            )
        return CheckItem(label, "ok", f"permissions {oct(mode)} ok")
    return CheckItem(label, "ok", "present")


def _inspect_systemd_unit_web_control_directives(
    unit_path: Path,
    *,
    required_profiles: Sequence[str] = (),
) -> tuple[bool, list[str]]:
    """Inspect a systemd unit's ``[Service]`` section for directives incompatible with Web Wake/Control."""
    if unit_path.is_symlink() or not unit_path.exists() or not unit_path.is_file():
        return False, []
    try:
        text = unit_path.read_text(encoding="utf-8")
    except OSError:
        return False, []

    in_service = False
    directives: dict[str, str] = {}
    rw_paths: list[Path] = []
    socket_transport = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_service = line.lower() == "[service]"
            continue
        if not in_service or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if key in (
            "User",
            "NoNewPrivileges",
            "RestrictSUIDSGID",
            "CapabilityBoundingSet",
            "ProtectHome",
            "ProtectSystem",
        ):
            directives[key] = val
        elif key == "Environment":
            if not val:
                socket_transport = False
            for token in shlex.split(val):
                if token.startswith("MUSE_PROFILE_TRANSPORT="):
                    socket_transport = token == "MUSE_PROFILE_TRANSPORT=socket"
        elif key == "ReadWritePaths":
            if val == "":
                rw_paths = []
            else:
                try:
                    tokens = shlex.split(val)
                except ValueError:
                    tokens = val.split()
                for tok in tokens:
                    cleaned = tok.lstrip("-+")
                    if cleaned.startswith("/"):
                        rw_paths.append(Path(cleaned))

    conflicts: list[str] = []
    if socket_transport:
        # Profile HOME and identity changes belong to the socket worker.
        if directives.get("User", "") in ("", "root", "0"):
            conflicts.append("socket transport requires a non-root User")
        return True, conflicts
    user_val = directives.get("User")
    if user_val is not None and user_val != "" and user_val not in ("root", "0"):
        conflicts.append(f"User={user_val}")
    nnp_val = directives.get("NoNewPrivileges")
    if nnp_val is not None and nnp_val.lower() in ("true", "yes", "1"):
        conflicts.append(f"NoNewPrivileges={nnp_val}")
    rsuid_val = directives.get("RestrictSUIDSGID")
    if rsuid_val is not None and rsuid_val.lower() in ("true", "yes", "1"):
        conflicts.append(f"RestrictSUIDSGID={rsuid_val}")
    cbs_val = directives.get("CapabilityBoundingSet")
    if cbs_val is not None and cbs_val == "":
        conflicts.append("CapabilityBoundingSet=")
    ph_val = directives.get("ProtectHome")
    if ph_val is not None and ph_val.lower() in ("true", "yes", "1", "read-only", "tmpfs"):
        conflicts.append(f"ProtectHome={ph_val}")
    ps_val = directives.get("ProtectSystem")
    if ps_val is not None and ps_val.lower() == "strict":
        missing_rw: list[str] = []
        seen_profiles: set[str] = set()
        for profile in required_profiles:
            prof = str(profile or "").strip()
            if not prof or prof in seen_profiles or not _PROFILE_USER_RE.fullmatch(prof):
                continue
            seen_profiles.add(prof)
            expected_dir = Path("/var/lib") / prof
            covered = any(
                rw == expected_dir or rw in expected_dir.parents for rw in rw_paths
            )
            if not covered:
                missing_rw.append(str(expected_dir))
        if missing_rw:
            conflicts.append(
                f"ProtectSystem=strict (ReadWritePaths missing {', '.join(missing_rw)})"
            )
    return True, conflicts


def _check_wechat_web_control_permissions(
    web_control_accounts: Sequence[Any],
    *,
    wechat_service_unit: str | Path | None,
    web_control_script: str | Path | None = None,
) -> CheckItem:
    script = Path(web_control_script) if web_control_script is not None else _WEB_CONTROL_SCRIPT
    if script.is_symlink():
        return CheckItem(
            "wechat.web_control_permissions",
            "crit",
            f"refusing symlink for worker script: {script}",
        )
    if not script.exists() or not script.is_file():
        return CheckItem(
            "wechat.web_control_permissions",
            "crit",
            f"worker script missing: {script}",
        )
    if os.name == "posix":
        script_mode = stat.S_IMODE(script.stat().st_mode)
        if not (script_mode & stat.S_IROTH):
            return CheckItem(
                "wechat.web_control_permissions",
                "crit",
                f"worker script {script} has mode {oct(script_mode)} (must be world-readable o+r for muse-wake-* workers)",
            )

    warnings: list[str] = []
    missing_profiles = [
        acct.name
        for acct in web_control_accounts
        if not (getattr(acct, "web_wake_profile", None) and getattr(acct, "web_wake_vm_sha256", ""))
    ]
    if missing_profiles:
        warnings.append(
            f"missing web_wake_profile/web_wake_vm_sha256 on account(s): {', '.join(missing_profiles)}"
        )

    unit_inspected = False
    if wechat_service_unit is not None:
        unit_path = Path(wechat_service_unit)
        if unit_path.is_symlink():
            unit_inspected = True
            warnings.append(
                f"refusing symlink for systemd unit {unit_path}; cannot verify service privileges"
            )
        else:
            required_profiles = required_web_wake_profiles(web_control_accounts)
            unit_inspected, conflicts = _inspect_systemd_unit_web_control_directives(
                unit_path, required_profiles=required_profiles
            )
            if unit_inspected and conflicts:
                warnings.append(
                    f"systemd unit {unit_path} contains non-root/no-setuid directive(s) incompatible with "
                    f"muse-wake-* Web Control workers: {', '.join(conflicts)}"
                )

    if not unit_inspected and os.name == "posix" and os.geteuid() != 0:
        warnings.append(
            "WeChat Web Control spawns muse-wake-* via setuid/runuser and cannot run under "
            "non-root User=wechat-muse with NoNewPrivileges=true (no systemd unit inspected and current euid != 0)"
        )

    if warnings:
        return CheckItem("wechat.web_control_permissions", "warn", "; ".join(warnings))
    if unit_inspected:
        return CheckItem(
            "wechat.web_control_permissions",
            "ok",
            f"worker script readable, profile bindings valid, systemd unit {wechat_service_unit} compatible",
        )
    return CheckItem(
        "wechat.web_control_permissions",
        "ok",
        "worker script readable and profile bindings valid",
    )


def _run_web_control_probe(
    *,
    worker_python: Path,
    script_path: Path,
    pythonpath: str,
    profile_user: str | None = None,
    pw_dir: str | None = None,
    runuser_bin: str | None = None,
) -> tuple[bool, dict[str, Any], str]:
    """Run a strictly read-only import & dependency probe for ``muse_web_control.py``.

    Always passes ``-B -s`` and ``PYTHONDONTWRITEBYTECODE=1`` so zero ``__pycache__``
    writes occur, never launches Chromium, never reads cookies/configs, and never prints secrets.
    """
    env: dict[str, str] = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if pw_dir:
        env["HOME"] = pw_dir
    elif os.environ.get("HOME"):
        env["HOME"] = os.environ["HOME"]
    if pythonpath:
        env["PYTHONPATH"] = pythonpath

    if profile_user is not None:
        ru = runuser_bin or shutil.which("runuser")
        if not ru:
            return False, {}, "runuser command not found"
        cmd = [
            ru,
            "-u",
            profile_user,
            "--",
            str(worker_python),
            "-B",
            "-s",
            "-c",
            _WEB_CONTROL_PROBE_CODE,
            str(script_path),
        ]
    else:
        cmd = [
            str(worker_python),
            "-B",
            "-s",
            "-c",
            _WEB_CONTROL_PROBE_CODE,
            str(script_path),
        ]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, {}, "worker probe timed out after 15s"
    except OSError as exc:
        return False, {}, f"worker probe execution error ({type(exc).__name__}: {exc})"

    if proc.returncode != 0:
        err_lines = [ln.strip() for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
        summary = err_lines[-1][:240] if err_lines else f"exit={proc.returncode}"
        return False, {}, f"exit={proc.returncode} ({summary})"

    out_lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not out_lines:
        return False, {}, "empty probe output"
    try:
        data = json.loads(out_lines[-1])
    except ValueError:
        return False, {}, "malformed probe JSON output"
    if not isinstance(data, dict) or not data.get("ok"):
        return False, {}, "probe did not report ok"
    return True, data, ""


def _check_web_control_worker_access(
    *,
    channel_prefix: str,
    worker_python: Path,
    accounts: Sequence[Any],
    web_control_script: str | Path | None = None,
) -> CheckItem:
    label = f"{channel_prefix}.web_control_worker"
    if not accounts:
        return CheckItem(label, "skip", "Web Control disabled on all accounts")

    script = Path(web_control_script) if web_control_script is not None else _WEB_CONTROL_SCRIPT
    if script.is_symlink():
        return CheckItem(label, "crit", f"refusing symlink for worker script: {script}")
    if not script.exists() or not script.is_file():
        return CheckItem(label, "crit", f"worker script missing: {script}")
    if os.name == "posix":
        mode = stat.S_IMODE(script.stat().st_mode)
        if not (mode & stat.S_IROTH):
            return CheckItem(
                label,
                "crit",
                f"worker script {script} has mode {oct(mode)} "
                "(not world-readable for muse-wake-* workers; run deploy.sh or chmod 0644)",
            )

    if not worker_python.is_file() or not os.access(worker_python, os.X_OK):
        return CheckItem(
            label,
            "crit",
            f"worker Python missing or not executable: {worker_python}",
        )

    profiles: list[str] = []
    invalid_profiles: list[str] = []
    for acct in accounts:
        raw_profile = getattr(acct, "web_wake_profile", None)
        if not raw_profile:
            continue
        prof = str(raw_profile)
        if not _PROFILE_USER_RE.fullmatch(prof):
            if prof not in invalid_profiles:
                invalid_profiles.append(prof)
        elif prof not in profiles:
            profiles.append(prof)
    if invalid_profiles:
        return CheckItem(
            label,
            "crit",
            f"invalid web_wake_profile syntax: {', '.join(invalid_profiles)}",
        )

    pythonpath = _discover_extra_pythonpath()
    is_root = os.name == "posix" and os.geteuid() == 0

    if is_root:
        runuser_bin = shutil.which("runuser")
        if profiles and runuser_bin:
            import pwd

            missing_users: list[str] = []
            existing_users: list[tuple[str, str]] = []
            for prof in profiles:
                try:
                    pw = pwd.getpwnam(prof)
                except KeyError:
                    missing_users.append(prof)
                else:
                    existing_users.append((prof, pw.pw_dir))

            if missing_users:
                local_ok, local_data, local_err = _run_web_control_probe(
                    worker_python=worker_python,
                    script_path=script,
                    pythonpath=pythonpath,
                )
                if not local_ok:
                    return CheckItem(
                        label,
                        "crit",
                        f"worker script failed read/import probe via {worker_python}: {local_err}",
                    )
                return CheckItem(
                    label,
                    "warn",
                    f"profile user(s) {', '.join(missing_users)} not found on host; "
                    "cross-user runuser probe skipped",
                    meta={
                        "missing_profiles": missing_users,
                        "playwright": bool(local_data.get("playwright")),
                        "musegadget": bool(local_data.get("musegadget")),
                    },
                )

            for prof, pw_dir in existing_users:
                ok, data, err = _run_web_control_probe(
                    worker_python=worker_python,
                    script_path=script,
                    pythonpath=pythonpath,
                    profile_user=prof,
                    pw_dir=pw_dir,
                    runuser_bin=runuser_bin,
                )
                if not ok:
                    return CheckItem(
                        label,
                        "crit",
                        f"worker probe failed as {prof} via {worker_python}: {err}",
                    )
                missing_runtime = [
                    dep
                    for dep, key in (
                        ("playwright", "playwright"),
                        ("musegadget.link_client", "musegadget"),
                    )
                    if not data.get(key)
                ]
                if missing_runtime:
                    return CheckItem(
                        label,
                        "crit",
                        f"missing required worker dependency as {prof} via {worker_python}: "
                        f"{', '.join(missing_runtime)}",
                        meta={
                            "profile": prof,
                            "playwright": bool(data.get("playwright")),
                            "musegadget": bool(data.get("musegadget")),
                        },
                    )
            return CheckItem(
                label,
                "ok",
                f"muse_web_control.py readable and importable as {', '.join(profiles)} via {worker_python}",
                meta={
                    "profiles": profiles,
                    "playwright": True,
                    "musegadget": True,
                },
            )

        ok, data, err = _run_web_control_probe(
            worker_python=worker_python,
            script_path=script,
            pythonpath=pythonpath,
        )
        if not ok:
            return CheckItem(
                label,
                "crit",
                f"worker script failed read/import probe via {worker_python}: {err}",
            )
        missing_runtime = [
            dep
            for dep, key in (
                ("playwright", "playwright"),
                ("musegadget.link_client", "musegadget"),
            )
            if not data.get(key)
        ]
        if missing_runtime:
            return CheckItem(
                label,
                "warn",
                f"script readable and importable via {worker_python}, but missing runtime dependency: "
                f"{', '.join(missing_runtime)}",
                meta={
                    "playwright": bool(data.get("playwright")),
                    "musegadget": bool(data.get("musegadget")),
                },
            )
        return CheckItem(
            label,
            "ok",
            f"muse_web_control.py readable and importable via {worker_python}",
            meta={"playwright": True, "musegadget": True},
        )

    ok, data, err = _run_web_control_probe(
        worker_python=worker_python,
        script_path=script,
        pythonpath=pythonpath,
    )
    if not ok:
        return CheckItem(
            label,
            "crit",
            f"worker script failed local read/import probe via {worker_python}: {err}",
        )
    return CheckItem(
        label,
        "ok",
        f"script readable (o+r) and locally importable via {worker_python}; "
        "cross-user runuser probe requires root",
        meta={
            "profiles": profiles,
            "playwright": bool(data.get("playwright")),
            "musegadget": bool(data.get("musegadget")),
        },
    )


def _load_wechat_config_module():
    wechat_dir = _REPO_ROOT / "wechat-bridge"
    if not wechat_dir.is_dir():
        return None
    if str(wechat_dir) not in sys.path:
        sys.path.insert(0, str(wechat_dir))
    import service_config  # type: ignore[import-not-found]

    return service_config


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists() or path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _dir_regular_stats(path: Path) -> tuple[int, int]:
    if not path.is_dir() or path.is_symlink():
        return 0, 0
    files = 0
    total_bytes = 0
    for root, dirs, names in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
        for name in names:
            fp = Path(root) / name
            try:
                st = fp.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                files += 1
                total_bytes += st.st_size
    return files, total_bytes


def run_preflight(
    *,
    tg_config: str | Path | None = None,
    wechat_config: str | Path | None = None,
    worker_python: str = DEFAULT_WORKER_PYTHON,
    wechat_python: str | None = None,
    wechat_service_unit: str | Path | None = DEFAULT_WECHAT_SERVICE_UNIT,
    web_control_script: str | Path | None = None,
) -> list[CheckItem]:
    items: list[CheckItem] = []

    py_ver = sys.version_info
    if py_ver >= (3, 10):
        items.append(
            CheckItem(
                "python",
                "ok",
                f"Python {py_ver.major}.{py_ver.minor}.{py_ver.micro}",
            )
        )
    else:
        items.append(
            CheckItem(
                "python",
                "crit",
                f"Python {py_ver.major}.{py_ver.minor} unsupported (requires 3.10+)",
            )
        )

    if tg_config is None and wechat_config is None:
        items.append(
            CheckItem(
                "config",
                "warn",
                "no --tg-config or --wechat-config provided; checked Python runtime only",
            )
        )
        return items

    if tg_config is not None:
        tg_path = Path(tg_config)
        perm_item = _check_private_mode(tg_path, "tg.config_permissions")
        items.append(perm_item)
        if tg_path.exists() and not tg_path.is_symlink():
            try:
                cfg: GatewayConfig = load_config(tg_path, check_permissions=False)
                items.append(
                    CheckItem(
                        "tg.config_schema",
                        "ok",
                        f"valid ({len(cfg.accounts)} account(s))",
                        {"accounts": [a.name for a in cfg.accounts]},
                    )
                )
                db_parent = Path(cfg.turn_db).parent
                if db_parent.exists() and os.access(db_parent, os.W_OK):
                    items.append(CheckItem("tg.turn_db_dir", "ok", f"writable: {db_parent}"))
                else:
                    items.append(
                        CheckItem("tg.turn_db_dir", "warn", f"not writable or missing: {db_parent}")
                    )
                tg_wc_accounts = tg_web_control_accounts(cfg)
                needs_web_worker = bool(tg_wc_accounts)
                if needs_web_worker:
                    wp = _effective_worker_python(cfg.web_control_python, worker_python)
                    if wp.is_file() and os.access(wp, os.X_OK):
                        items.append(
                            CheckItem("tg.web_control_venv", "ok", f"executable: {wp}")
                        )
                    else:
                        items.append(
                            CheckItem(
                                "tg.web_control_venv",
                                "crit",
                                f"native approvals or /screen enabled, but worker Python missing or not executable file: {wp}",
                            )
                        )
                    items.append(
                        _check_web_control_worker_access(
                            channel_prefix="tg",
                            worker_python=wp,
                            accounts=tg_wc_accounts,
                            web_control_script=web_control_script,
                        )
                    )
                else:
                    items.append(
                        CheckItem(
                            "tg.web_control_venv",
                            "skip",
                            "native approvals and /screen disabled on all accounts",
                        )
                    )
                    items.append(
                        CheckItem(
                            "tg.web_control_worker",
                            "skip",
                            "native approvals and /screen disabled on all accounts",
                        )
                    )
            except Exception as exc:
                items.append(CheckItem("tg.config_schema", "crit", f"invalid config: {exc}"))

    if wechat_config is not None:
        wc_path = Path(wechat_config)
        items.append(_check_private_mode(wc_path, "wechat.config_permissions"))
        missing_deps = [
            dep for dep in ("httpx", "cryptography") if importlib.util.find_spec(dep) is None
        ]
        if missing_deps:
            alt_py = Path(wechat_python or DEFAULT_WECHAT_PYTHON)
            if alt_py.is_file() and os.access(alt_py, os.X_OK):
                probe = subprocess.run(
                    [str(alt_py), "-c", "import httpx, cryptography"],
                    capture_output=True,
                    timeout=10,
                )
                if probe.returncode == 0:
                    missing_deps = []
        if missing_deps:
            items.append(
                CheckItem(
                    "wechat.dependencies",
                    "crit",
                    f"missing Python packages: {', '.join(missing_deps)}",
                )
            )
        else:
            items.append(CheckItem("wechat.dependencies", "ok", "httpx & cryptography installed"))

        if wc_path.exists() and not wc_path.is_symlink():
            sc_mod = _load_wechat_config_module()
            if sc_mod is None:
                items.append(
                    CheckItem("wechat.config_schema", "crit", "wechat-bridge directory not found")
                )
            else:
                try:
                    wcfg = sc_mod.load_wechat_config(wc_path)
                    items.append(
                        CheckItem(
                            "wechat.config_schema",
                            "ok",
                            f"valid ({len(wcfg.accounts)} account(s))",
                            {"accounts": [a.name for a in wcfg.accounts]},
                        )
                    )
                    wdb_parent = Path(wcfg.turn_db).parent
                    if wdb_parent.exists() and os.access(wdb_parent, os.W_OK):
                        items.append(
                            CheckItem("wechat.turn_db_dir", "ok", f"writable: {wdb_parent}")
                        )
                    else:
                        items.append(
                            CheckItem(
                                "wechat.turn_db_dir",
                                "warn",
                                f"not writable or missing: {wdb_parent}",
                            )
                        )
                    cred_dir = Path(wcfg.credential_dir)
                    items.append(_check_wechat_credential_parent_dir(cred_dir))
                    for acct in wcfg.accounts:
                        acct_cred_dir = cred_dir / acct.name
                        acct_dir_item = _check_wechat_credential_account_dir(
                            acct_cred_dir, f"wechat.credential_dir.{acct.name}"
                        )
                        if acct_dir_item is not None:
                            items.append(acct_dir_item)
                        cred_file = acct_cred_dir / "credentials.json"
                        if not cred_file.exists() and not cred_file.is_symlink():
                            items.append(
                                CheckItem(
                                    f"wechat.credentials.{acct.name}",
                                    "warn",
                                    "not logged in yet (run wechat-bridge/login.py)",
                                )
                            )
                        else:
                            items.append(
                                _check_private_mode(
                                    cred_file, f"wechat.credentials.{acct.name}"
                                )
                            )

                    web_control_accounts = wechat_web_control_accounts(wcfg)
                    needs_wechat_web_worker = bool(web_control_accounts)
                    if needs_wechat_web_worker:
                        wwp = _effective_worker_python(wcfg.web_control_python, worker_python)
                        if wwp.is_file() and os.access(wwp, os.X_OK):
                            items.append(
                                CheckItem("wechat.web_control_venv", "ok", f"executable: {wwp}")
                            )
                        else:
                            items.append(
                                CheckItem(
                                    "wechat.web_control_venv",
                                    "crit",
                                    f"WeChat native approvals or /screen enabled, but worker Python missing or not executable file: {wwp}",
                                )
                            )
                        items.append(
                            _check_wechat_web_control_permissions(
                                web_control_accounts,
                                wechat_service_unit=wechat_service_unit,
                                web_control_script=web_control_script,
                            )
                        )
                        items.append(
                            _check_web_control_worker_access(
                                channel_prefix="wechat",
                                worker_python=wwp,
                                accounts=web_control_accounts,
                                web_control_script=web_control_script,
                            )
                        )
                    else:
                        items.append(
                            CheckItem(
                                "wechat.web_control_venv",
                                "skip",
                                "WeChat native approvals and /screen disabled on all accounts",
                            )
                        )
                        items.append(
                            CheckItem(
                                "wechat.web_control_permissions",
                                "skip",
                                "WeChat native approvals and /screen disabled on all accounts",
                            )
                        )
                        items.append(
                            CheckItem(
                                "wechat.web_control_worker",
                                "skip",
                                "WeChat native approvals and /screen disabled on all accounts",
                            )
                        )
                except Exception as exc:
                    items.append(
                        CheckItem("wechat.config_schema", "crit", f"invalid config: {exc}")
                    )

    return items


def _inspect_ledger(db_path: Path) -> list[CheckItem]:
    items: list[CheckItem] = []
    if db_path.is_symlink():
        items.append(CheckItem("ledger.db", "crit", f"refusing symlinked ledger database: {db_path}"))
        return items
    if not db_path.exists():
        items.append(CheckItem("ledger.db", "warn", f"database not created yet: {db_path}"))
        return items
    conn: sqlite3.Connection | None = None
    lease_conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        integrity = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        open_turns = 0
        if "turns" in tables:
            marks = ",".join("?" for _ in ACTIVE_TURN_STATUSES)
            open_turns = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM turns WHERE status IN ({marks})",
                    tuple(ACTIVE_TURN_STATUSES),
                ).fetchone()[0]
            )
        pending_outbound = 0
        failed_outbound = 0
        if "outbound_deliveries" in tables:
            pending_outbound = int(
                conn.execute(
                    "SELECT COUNT(*) FROM outbound_deliveries WHERE status IN ('pending', 'pending_refresh')"
                ).fetchone()[0]
            )
            failed_outbound = int(
                conn.execute(
                    "SELECT COUNT(*) FROM outbound_deliveries WHERE status IN ('uncertain', 'rejected', 'dead_letter')"
                ).fetchone()[0]
            )
        health = {
            "integrity": integrity,
            "journal_mode": journal_mode,
            "open_turns": open_turns,
            "pending_outbound": pending_outbound,
            "failed_outbound": failed_outbound,
        }
        if integrity == ["ok"]:
            mode_status = "ok" if journal_mode == "wal" else "warn"
            items.append(
                CheckItem(
                    "ledger.integrity",
                    mode_status,
                    f"SQLite {journal_mode.upper()} ok (open_turns={open_turns}, pending_outbound={pending_outbound})",
                    meta=health,
                )
            )
        else:
            items.append(
                CheckItem("ledger.integrity", "crit", f"integrity check failed: {integrity}")
            )
        if failed_outbound > 0:
            items.append(
                CheckItem(
                    "ledger.outbound_failures",
                    "warn",
                    f"{failed_outbound} failed/uncertain outbound delivery row(s)",
                )
            )
        lease_db = Path(default_lease_db_path(str(db_path)))
        if lease_db.is_symlink():
            items.append(CheckItem("ledger.leases", "crit", f"refusing symlinked lease database: {lease_db}"))
        elif lease_db.exists():
            # Strictly read-only inspection: never mutate or chmod the live lease DB.
            lease_conn = sqlite3.connect(f"{lease_db.resolve().as_uri()}?mode=ro", uri=True)
            ltables = {
                r[0]
                for r in lease_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            active_count = 0
            if "runtime_leases" in ltables:
                active_count = int(
                    lease_conn.execute(
                        "SELECT COUNT(*) FROM runtime_leases WHERE expires_at > ?",
                        (time.time(),),
                    ).fetchone()[0]
                )
            items.append(
                CheckItem(
                    "ledger.leases",
                    "ok",
                    f"{active_count} active cross-process lease(s) (read-only)",
                    meta={"active_leases": active_count},
                )
            )
    except Exception as exc:
        items.append(CheckItem("ledger.db", "crit", f"failed to inspect ledger: {exc}"))
    finally:
        if conn is not None:
            conn.close()
        if lease_conn is not None:
            lease_conn.close()
    return items


async def run_health(
    *,
    tg_config: str | Path | None = None,
    wechat_config: str | Path | None = None,
    offline: bool = False,
    tg_probe_factory: Callable[[str], Any] = TelegramClient,
) -> list[CheckItem]:
    items: list[CheckItem] = []
    inspected_dbs: set[Path] = set()

    if tg_config is not None:
        tg_path = Path(tg_config)
        try:
            cfg = load_config(tg_path, check_permissions=True)
        except Exception as exc:
            items.append(CheckItem("tg.config", "crit", str(exc)))
        else:
            raw_db_path = Path(cfg.turn_db)
            dedup_key = raw_db_path if raw_db_path.is_symlink() else raw_db_path.resolve()
            if dedup_key not in inspected_dbs:
                inspected_dbs.add(dedup_key)
                items.extend(_inspect_ledger(raw_db_path))
            for acct in cfg.accounts:
                if offline:
                    items.append(
                        CheckItem(
                            f"tg.probe.{acct.name}",
                            "skip",
                            "offline mode (--offline)",
                        )
                    )
                    continue
                try:
                    if tg_probe_factory is TelegramClient:
                        tg = TelegramClient(
                            acct.bot_token,
                            api_base=cfg.telegram_api_base,
                            allowed_hosts=cfg.telegram_api_allowed_hosts,
                            allow_insecure_localhost=cfg.allow_insecure_localhost,
                        )
                    else:
                        tg = tg_probe_factory(acct.bot_token)
                    me = await tg.get_me()
                    username = str(me.get("username") or "")
                    items.append(
                        CheckItem(
                            f"tg.probe.{acct.name}",
                            "ok",
                            f"Telegram API ok (@{username})" if username else "Telegram API ok",
                        )
                    )
                except Exception as exc:
                    # Never include token in error output
                    items.append(
                        CheckItem(
                            f"tg.probe.{acct.name}",
                            "crit",
                            f"Telegram getMe failed ({type(exc).__name__})",
                        )
                    )

    if wechat_config is not None:
        wc_path = Path(wechat_config)
        sc_mod = _load_wechat_config_module()
        if sc_mod is None:
            items.append(CheckItem("wechat.config", "crit", "wechat-bridge directory not found"))
        else:
            try:
                wcfg = sc_mod.load_wechat_config(wc_path)
            except Exception as exc:
                items.append(CheckItem("wechat.config", "crit", str(exc)))
            else:
                raw_db_path = Path(wcfg.turn_db)
                dedup_key = raw_db_path if raw_db_path.is_symlink() else raw_db_path.resolve()
                if dedup_key not in inspected_dbs:
                    inspected_dbs.add(dedup_key)
                    items.extend(_inspect_ledger(raw_db_path))
                state_dir = Path(wcfg.state_file).parent
                for acct in wcfg.accounts:
                    cred_file = Path(wcfg.credential_dir) / acct.name / "credentials.json"
                    if not cred_file.exists():
                        items.append(
                            CheckItem(
                                f"wechat.session.{acct.name}",
                                "warn",
                                "no saved credentials (QR scan required)",
                            )
                        )
                    else:
                        cred_data = _read_json_safe(cred_file)
                        if not cred_data or not cred_data.get("token"):
                            items.append(
                                CheckItem(
                                    f"wechat.session.{acct.name}",
                                    "crit",
                                    "credentials file unreadable or incomplete",
                                )
                            )
                        else:
                            age_sec = max(0, int(time.time() - cred_file.stat().st_mtime))
                            items.append(
                                CheckItem(
                                    f"wechat.session.{acct.name}",
                                    "ok",
                                    f"credentials present (age {age_sec // 3600}h {(age_sec % 3600) // 60}m)",
                                    meta={"age_sec": age_sec, "bot_id": str(cred_data.get("bot_id") or "")},
                                )
                            )
                    alert_file = state_dir / "alerts" / f"{acct.name}.json"
                    if not alert_file.exists():
                        items.append(
                            CheckItem(f"wechat.alert.{acct.name}", "ok", "no active alerts")
                        )
                    else:
                        alert_data = _read_json_safe(alert_file)
                        if alert_data is None:
                            items.append(
                                CheckItem(
                                    f"wechat.alert.{acct.name}",
                                    "warn",
                                    "alert state file unreadable or corrupted",
                                )
                            )
                        elif alert_data.get("expired_alerted"):
                            items.append(
                                CheckItem(
                                    f"wechat.alert.{acct.name}",
                                    "crit",
                                    "WeChat session expired alert active (QR re-login required)",
                                )
                            )
                        elif alert_data.get("poll_fail_alerted"):
                            items.append(
                                CheckItem(
                                    f"wechat.alert.{acct.name}",
                                    "warn",
                                    "WeChat polling failure alert active",
                                )
                            )
                        elif alert_data.get("stale_first_seen"):
                            items.append(
                                CheckItem(
                                    f"wechat.alert.{acct.name}",
                                    "warn",
                                    "WeChat token in -14 stale grace window",
                                )
                            )
                        elif alert_data.get("poll_err_first_seen"):
                            items.append(
                                CheckItem(
                                    f"wechat.alert.{acct.name}",
                                    "warn",
                                    "WeChat polling experiencing transient errors",
                                )
                            )
                        else:
                            items.append(
                                CheckItem(f"wechat.alert.{acct.name}", "ok", "no active alerts")
                            )

    if not items:
        items.append(
            CheckItem("health", "warn", "no --tg-config or --wechat-config provided")
        )
    return items


def _count_active_leases_ro(lease_db: Path, *, now: float) -> int:
    """Count active runtime leases strictly read-only without creating or mutating the DB."""
    if not lease_db.exists() or lease_db.is_symlink():
        return 0
    conn = sqlite3.connect(f"{lease_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "runtime_leases" not in tables:
            return 0
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM runtime_leases WHERE expires_at > ?",
                (float(now),),
            ).fetchone()[0]
        )
    finally:
        conn.close()


def _count_undelivered_alerts_ro(
    alert_db: Path, *, target_channel: str = "telegram"
) -> int:
    """Count undelivered cross-channel alerts strictly read-only via ?mode=ro."""
    if not alert_db.exists() or alert_db.is_symlink():
        return 0
    conn = sqlite3.connect(f"{alert_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "channel_alerts" not in tables:
            return 0
        if "channel_alert_deliveries" not in tables:
            return int(conn.execute("SELECT COUNT(*) FROM channel_alerts").fetchone()[0])
        return int(
            conn.execute(
                "SELECT COUNT(*)"
                " FROM channel_alerts a"
                " LEFT JOIN channel_alert_deliveries d"
                "   ON d.alert_id = a.id AND d.target_channel = ?"
                " WHERE d.alert_id IS NULL",
                (target_channel,),
            ).fetchone()[0]
        )
    finally:
        conn.close()


def collect_stats(
    *,
    tg_config: str | Path | None = None,
    wechat_config: str | Path | None = None,
) -> dict[str, Any]:
    """Pure local read-only operational snapshot (no network calls)."""
    now = time.time()
    snapshot: dict[str, Any] = {"generated_at": int(now), "ledger": {}, "wechat": {}}
    db_paths: list[Path] = []

    if tg_config is not None:
        cfg = load_config(tg_config, check_permissions=False)
        db_paths.append(Path(cfg.turn_db))
        snapshot["telegram"] = {
            "accounts": [
                {
                    "name": a.name,
                    "enable_native_approvals": a.enable_native_approvals,
                    "enable_browser_screenshots": a.enable_browser_screenshots,
                    "enable_live_browser_preview": a.enable_live_browser_preview,
                    "notify_native_approvals": a.notify_native_approvals,
                }
                for a in cfg.accounts
            ]
        }

    if wechat_config is not None:
        sc_mod = _load_wechat_config_module()
        if sc_mod is not None:
            wcfg = sc_mod.load_wechat_config(wechat_config)
            db_paths.append(Path(wcfg.turn_db))
            state_dir = Path(wcfg.state_file).parent
            cred_dir = Path(wcfg.credential_dir)
            inbox_files, inbox_bytes = _dir_regular_stats(Path(wcfg.inbox_dir))
            quote_counts: dict[str, int] = {}
            session_ages: dict[str, int] = {}
            alerts_by_account: dict[str, dict[str, int]] = {}
            for acct in wcfg.accounts:
                count = 0
                qdir = state_dir / "quotes" / acct.name
                if qdir.is_dir() and not qdir.is_symlink():
                    for qf in qdir.glob("*.json"):
                        qdata = _read_json_safe(qf)
                        if isinstance(qdata, dict):
                            by_id = qdata.get("by_id")
                            if isinstance(by_id, dict):
                                count += len(by_id)
                legacy_q = _read_json_safe(state_dir / "quotes" / f"{acct.name}.json")
                if isinstance(legacy_q, dict):
                    by_id = legacy_q.get("by_id")
                    if isinstance(by_id, dict):
                        count += len(by_id)
                quote_counts[acct.name] = count

                cred_file = cred_dir / acct.name / "credentials.json"
                if cred_file.exists() and not cred_file.is_symlink():
                    cred_data = _read_json_safe(cred_file)
                    if cred_data and cred_data.get("token"):
                        try:
                            session_ages[acct.name] = max(
                                0, int(now - cred_file.stat().st_mtime)
                            )
                        except OSError:
                            pass

                acct_alerts: dict[str, int] = {
                    "expired": 0,
                    "poll_fail": 0,
                    "stale": 0,
                    "poll_error": 0,
                }
                alert_file = state_dir / "alerts" / f"{acct.name}.json"
                if alert_file.exists() and not alert_file.is_symlink():
                    alert_data = _read_json_safe(alert_file)
                    if alert_data is None:
                        acct_alerts["corrupt"] = 1
                    else:
                        if alert_data.get("expired_alerted"):
                            acct_alerts["expired"] = 1
                        if alert_data.get("poll_fail_alerted"):
                            acct_alerts["poll_fail"] = 1
                        if alert_data.get("stale_first_seen"):
                            acct_alerts["stale"] = 1
                        if alert_data.get("poll_err_first_seen"):
                            acct_alerts["poll_error"] = 1
                alerts_by_account[acct.name] = acct_alerts

            snapshot["wechat"] = {
                "accounts": [a.name for a in wcfg.accounts],
                "inbox_files": inbox_files,
                "inbox_bytes": inbox_bytes,
                "quote_cache_entries": quote_counts,
                "session_age_seconds": session_ages,
                "alerts": alerts_by_account,
            }

    seen: set[Path] = set()
    for dbp in db_paths:
        # Check symlink status BEFORE resolving so symlinked DB files are rejected.
        if dbp.is_symlink():
            continue
        resolved_dbp = dbp.resolve()
        if resolved_dbp in seen:
            continue
        seen.add(resolved_dbp)
        lease_db = Path(default_lease_db_path(str(dbp)))
        alert_db = Path(default_alert_db_path(str(dbp)))
        has_db = dbp.exists() and not dbp.is_symlink()
        has_lease = lease_db.exists() and not lease_db.is_symlink()
        has_alert = alert_db.exists() and not alert_db.is_symlink()
        if not (has_db or has_lease or has_alert):
            continue

        stats_for_db: dict[str, Any] = {}
        if has_db:
            conn = sqlite3.connect(f"{dbp.resolve().as_uri()}?mode=ro", uri=True)
            try:
                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "turns" in tables:
                    stats_for_db["turns_by_status"] = {
                        str(status): int(cnt)
                        for status, cnt in conn.execute(
                            "SELECT status, COUNT(*) FROM turns GROUP BY status"
                        ).fetchall()
                    }
                    marks = ",".join("?" for _ in ACTIVE_TURN_STATUSES)
                    stats_for_db["open_turns"] = int(
                        conn.execute(
                            f"SELECT COUNT(*) FROM turns WHERE status IN ({marks})",
                            tuple(ACTIVE_TURN_STATUSES),
                        ).fetchone()[0]
                    )
                if "outbound_deliveries" in tables:
                    stats_for_db["outbound_by_status"] = {
                        str(status): int(cnt)
                        for status, cnt in conn.execute(
                            "SELECT status, COUNT(*) FROM outbound_deliveries GROUP BY status"
                        ).fetchall()
                    }
                    by_ch_status: dict[str, dict[str, int]] = {}
                    for ch, st, cnt in conn.execute(
                        "SELECT channel, status, COUNT(*) FROM outbound_deliveries GROUP BY channel, status"
                    ).fetchall():
                        by_ch_status.setdefault(str(ch), {})[str(st)] = int(cnt)
                    stats_for_db["outbound_by_channel_status"] = by_ch_status
                if "approval_requests" in tables:
                    stats_for_db["approvals_by_state"] = {
                        str(state): int(cnt)
                        for state, cnt in conn.execute(
                            "SELECT state, COUNT(*) FROM approval_requests GROUP BY state"
                        ).fetchall()
                    }
            finally:
                conn.close()

        stats_for_db["active_leases"] = _count_active_leases_ro(lease_db, now=now)
        stats_for_db["channel_alerts_undelivered"] = {
            "telegram": _count_undelivered_alerts_ro(
                alert_db, target_channel="telegram"
            )
        }
        snapshot["ledger"][str(dbp)] = stats_for_db

    return snapshot


def _escape_prom_label(value: Any) -> str:
    """Escape a Prometheus label value per text exposition format 0.0.4."""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
    )


def _format_prom_labels(labels: Mapping[str, Any]) -> str:
    if not labels:
        return ""
    parts = [f'{key}="{_escape_prom_label(val)}"' for key, val in labels.items()]
    return "{" + ",".join(parts) + "}"


def _as_int_metric(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def format_prometheus_metrics(snapshot: Mapping[str, Any]) -> str:
    """Render a local ``collect_stats()`` snapshot in Prometheus text exposition format.

    Strictly read-only text formatting: never performs network calls, never opens
    listening ports, and never includes secrets, credentials, cookies, or message payloads.
    """
    lines: list[str] = []

    def _emit_family(
        name: str,
        help_text: str,
        samples: Sequence[tuple[Mapping[str, Any], int]],
    ) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} gauge")
        for labels, val in samples:
            lines.append(f"{name}{_format_prom_labels(labels)} {val}")

    turns_by_status: dict[str, int] = {}
    open_turns = 0
    outbound_by_ch_status: dict[tuple[str, str], int] = {}
    approvals_by_state: dict[str, int] = {}
    active_leases = 0
    alerts_undelivered: dict[str, int] = {"telegram": 0}

    ledger = snapshot.get("ledger")
    if isinstance(ledger, Mapping):
        for db_stats in ledger.values():
            if not isinstance(db_stats, Mapping):
                continue
            raw_turns = db_stats.get("turns_by_status")
            if isinstance(raw_turns, Mapping):
                for status, cnt in raw_turns.items():
                    key = str(status)
                    turns_by_status[key] = turns_by_status.get(key, 0) + _as_int_metric(cnt)
            if "open_turns" in db_stats:
                open_turns += _as_int_metric(db_stats.get("open_turns"))
            elif isinstance(raw_turns, Mapping):
                for active_st in ACTIVE_TURN_STATUSES:
                    open_turns += _as_int_metric(raw_turns.get(active_st, 0))

            raw_out_ch = db_stats.get("outbound_by_channel_status")
            if isinstance(raw_out_ch, Mapping):
                for channel, status_map in raw_out_ch.items():
                    if not isinstance(status_map, Mapping):
                        continue
                    for status, cnt in status_map.items():
                        pair = (str(channel), str(status))
                        outbound_by_ch_status[pair] = (
                            outbound_by_ch_status.get(pair, 0) + _as_int_metric(cnt)
                        )
            else:
                raw_out = db_stats.get("outbound_by_status")
                if isinstance(raw_out, Mapping):
                    for status, cnt in raw_out.items():
                        pair = ("unknown", str(status))
                        outbound_by_ch_status[pair] = (
                            outbound_by_ch_status.get(pair, 0) + _as_int_metric(cnt)
                        )

            raw_approvals = db_stats.get("approvals_by_state")
            if isinstance(raw_approvals, Mapping):
                for state, cnt in raw_approvals.items():
                    key = str(state)
                    approvals_by_state[key] = (
                        approvals_by_state.get(key, 0) + _as_int_metric(cnt)
                    )

            active_leases += _as_int_metric(db_stats.get("active_leases", 0))

            raw_alerts = db_stats.get("channel_alerts_undelivered")
            if isinstance(raw_alerts, Mapping):
                for target_ch, cnt in raw_alerts.items():
                    tkey = str(target_ch)
                    alerts_undelivered[tkey] = (
                        alerts_undelivered.get(tkey, 0) + _as_int_metric(cnt)
                    )

    _emit_family(
        "muse_bridge_ledger_turns",
        "Number of turns currently stored in the local SQLite ledger by status.",
        [({"status": st}, cnt) for st, cnt in sorted(turns_by_status.items())],
    )
    _emit_family(
        "muse_bridge_ledger_open_turns",
        "Number of currently open or in-flight turns in the local SQLite ledger.",
        [({}, open_turns)],
    )
    _emit_family(
        "muse_bridge_outbound_deliveries",
        "Number of outbound delivery rows in the local SQLite ledger by channel and status.",
        [
            ({"channel": ch, "status": st}, cnt)
            for (ch, st), cnt in sorted(outbound_by_ch_status.items())
        ],
    )
    if approvals_by_state:
        _emit_family(
            "muse_bridge_approvals",
            "Number of native approval request rows in the local SQLite ledger by state.",
            [({"state": st}, cnt) for st, cnt in sorted(approvals_by_state.items())],
        )
    _emit_family(
        "muse_bridge_active_leases",
        "Number of active non-expired cross-process runtime leases.",
        [({}, active_leases)],
    )
    _emit_family(
        "muse_bridge_channel_alerts_undelivered",
        "Number of undelivered inter-channel alerts pending delivery per target channel.",
        [
            ({"target_channel": target_ch}, cnt)
            for target_ch, cnt in sorted(alerts_undelivered.items())
        ],
    )

    wechat = snapshot.get("wechat")
    session_age_samples: list[tuple[Mapping[str, Any], int]] = []
    alert_active_samples: list[tuple[Mapping[str, Any], int]] = []
    if isinstance(wechat, Mapping):
        raw_ages = wechat.get("session_age_seconds")
        if isinstance(raw_ages, Mapping):
            for acct, age in sorted(raw_ages.items()):
                session_age_samples.append(
                    ({"account": str(acct)}, max(0, _as_int_metric(age)))
                )
        raw_wc_alerts = wechat.get("alerts")
        if isinstance(raw_wc_alerts, Mapping):
            for acct, kinds in sorted(raw_wc_alerts.items()):
                if not isinstance(kinds, Mapping):
                    continue
                for kind, active in sorted(kinds.items()):
                    alert_active_samples.append(
                        (
                            {"account": str(acct), "kind": str(kind)},
                            1 if _as_int_metric(active) else 0,
                        )
                    )

    _emit_family(
        "muse_bridge_wechat_session_age_seconds",
        "Age in seconds of each WeChat account credential file.",
        session_age_samples,
    )
    _emit_family(
        "muse_bridge_wechat_alert_active",
        "Whether a WeChat operational alert condition is active (1) or clear (0).",
        alert_active_samples,
    )

    if isinstance(wechat, Mapping):
        if "inbox_files" in wechat:
            _emit_family(
                "muse_bridge_wechat_inbox_files",
                "Number of regular files currently in the WeChat inbox directory.",
                [({}, max(0, _as_int_metric(wechat.get("inbox_files"))))],
            )
        if "inbox_bytes" in wechat:
            _emit_family(
                "muse_bridge_wechat_inbox_bytes",
                "Total size in bytes of regular files currently in the WeChat inbox directory.",
                [({}, max(0, _as_int_metric(wechat.get("inbox_bytes"))))],
            )

    if "generated_at" in snapshot:
        _emit_family(
            "muse_bridge_stats_generated_timestamp_seconds",
            "Unix timestamp when the local read-only stats snapshot was generated.",
            [({}, max(0, _as_int_metric(snapshot.get("generated_at"))))],
        )

    return "\n".join(lines) + "\n"


async def run_smoke_test(
    *,
    tg_config: str | Path | None = None,
    wechat_config: str | Path | None = None,
    no_send: bool = True,
    worker_python: str = DEFAULT_WORKER_PYTHON,
    wechat_python: str = DEFAULT_WECHAT_PYTHON,
    wechat_service_unit: str | Path | None = DEFAULT_WECHAT_SERVICE_UNIT,
    tg_probe_factory: Callable[[str], Any] = TelegramClient,
) -> list[CheckItem]:
    items = run_preflight(
        tg_config=tg_config,
        wechat_config=wechat_config,
        worker_python=worker_python,
        wechat_python=wechat_python,
        wechat_service_unit=wechat_service_unit,
    )
    items.extend(
        await run_health(
            tg_config=tg_config,
            wechat_config=wechat_config,
            offline=no_send,
            tg_probe_factory=tg_probe_factory,
        )
    )
    return items


def _print_report(
    command: str, items: Sequence[CheckItem], *, as_json: bool = False
) -> int:
    code = _overall_exit_code(items)
    if as_json:
        print(
            json.dumps(
                {
                    "command": command,
                    "exit_code": code,
                    "status": {0: "OK", 1: "WARN", 2: "CRIT"}[code],
                    "checks": [i.to_dict() for i in items],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return code
    tag_map = {"ok": "OK  ", "warn": "WARN", "crit": "CRIT", "skip": "SKIP"}
    for item in items:
        print(f"[{tag_map.get(item.status, 'INFO')}] {item.name}: {item.detail}")
    summary = {0: "OK", 1: "WARN", 2: "CRIT"}[code]
    print(f"RESULT ({command}): {summary} (exit={code})")
    return code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Unified ops diagnostics CLI for Telegram & WeChat Muse Bridge"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--tg-config", default=None, help="Path to tg-muse-gateway config.json")
        p.add_argument("--wechat-config", default=None, help="Path to wechat-muse-bridge config.json")
        p.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    p_pre = sub.add_parser("preflight", help="Validate environment, configs, permissions, and venvs")
    _add_common(p_pre)
    p_pre.add_argument("--worker-python", default=DEFAULT_WORKER_PYTHON)
    p_pre.add_argument("--wechat-python", default=DEFAULT_WECHAT_PYTHON)
    p_pre.add_argument("--wechat-service-unit", default=DEFAULT_WECHAT_SERVICE_UNIT)
    p_pre.add_argument(
        "--web-control-script",
        default=None,
        help="Optional override path to muse_web_control.py for worker readability/import probes",
    )

    p_health = sub.add_parser("health", help="Inspect ledger, leases, sessions, alerts, and live probes")
    _add_common(p_health)
    p_health.add_argument("--offline", action="store_true", help="Skip live remote API probes")

    p_stats = sub.add_parser("stats", help="Pure local read-only operational snapshot")
    _add_common(p_stats)
    p_stats.add_argument(
        "--prometheus",
        action="store_true",
        help="Emit local read-only Prometheus text exposition metrics (no HTTP server)",
    )

    p_smoke = sub.add_parser("smoke-test", help="End-to-end preflight + health smoke self-check")
    _add_common(p_smoke)
    p_smoke.add_argument("--no-send", action="store_true", help="Offline smoke check without live probes")
    p_smoke.add_argument("--worker-python", default=DEFAULT_WORKER_PYTHON)
    p_smoke.add_argument("--wechat-python", default=DEFAULT_WECHAT_PYTHON)
    p_smoke.add_argument("--wechat-service-unit", default=DEFAULT_WECHAT_SERVICE_UNIT)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "preflight":
        items = run_preflight(
            tg_config=args.tg_config,
            wechat_config=args.wechat_config,
            worker_python=args.worker_python,
            wechat_python=args.wechat_python,
            wechat_service_unit=args.wechat_service_unit,
            web_control_script=args.web_control_script,
        )
        return _print_report("preflight", items, as_json=args.json)
    if args.command == "health":
        items = asyncio.run(
            run_health(
                tg_config=args.tg_config,
                wechat_config=args.wechat_config,
                offline=args.offline,
            )
        )
        return _print_report("health", items, as_json=args.json)
    if args.command == "stats":
        if args.json and args.prometheus:
            print("ERROR: --json and --prometheus are mutually exclusive", file=sys.stderr)
            return EXIT_CRIT
        try:
            snap = collect_stats(
                tg_config=args.tg_config,
                wechat_config=args.wechat_config,
            )
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_CRIT
        if args.prometheus:
            sys.stdout.write(format_prometheus_metrics(snap))
            return EXIT_OK
        print(json.dumps(snap, ensure_ascii=False, indent=2))
        return EXIT_OK
    if args.command == "smoke-test":
        items = asyncio.run(
            run_smoke_test(
                tg_config=args.tg_config,
                wechat_config=args.wechat_config,
                no_send=args.no_send,
                worker_python=args.worker_python,
                wechat_python=args.wechat_python,
                wechat_service_unit=args.wechat_service_unit,
            )
        )
        return _print_report("smoke-test", items, as_json=args.json)
    return EXIT_CRIT


if __name__ == "__main__":
    raise SystemExit(main())
