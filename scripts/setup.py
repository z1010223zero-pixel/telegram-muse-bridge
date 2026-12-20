#!/usr/bin/env python3
"""Interactive and non-interactive onboarding wizard for Telegram & WeChat Muse Bridge.

Pure Python 3.10+/3.11+ standard-library utility (zero third-party dependencies).
Generates 0600 private configuration JSON files and 0644 hardened systemd units,
preserves all fail-closed defaults, never logs or echoes secrets, and optionally
validates the generated configuration via ``muse_doctor.py preflight``.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

DEFAULT_INSTALL_DIR = "/opt/telegram-muse-bridge"
DEFAULT_TG_CONFIG = "/etc/tg-muse-gateway/config.json"
DEFAULT_WECHAT_CONFIG = "/etc/wechat-muse-bridge/config.json"
DEFAULT_TURN_DB = "/var/lib/tg-muse-gateway/turns.sqlite3"
DEFAULT_TG_STATE_FILE = "/var/lib/tg-muse-gateway/state.json"
DEFAULT_TG_INBOX_DIR = "/var/lib/tg-muse-inbox"
DEFAULT_WECHAT_STATE_FILE = "/var/lib/wechat-muse-bridge/state.json"
DEFAULT_WECHAT_CREDENTIAL_DIR = "/var/lib/wechat-muse-bridge/credentials"
DEFAULT_WECHAT_INBOX_DIR = "/var/lib/wechat-muse-inbox"
DEFAULT_SYSTEMD_DIR = "/etc/systemd/system"
DEFAULT_SHARED_GROUP = "muse-bridge"
DEFAULT_TG_PYTHON = "/usr/bin/python3"
DEFAULT_WECHAT_PYTHON = "/opt/wechat-muse-bridge/venv/bin/python"
DEFAULT_BOT_TOKEN_ENV = "MUSE_SETUP_TG_BOT_TOKEN"

_POSIX_GROUP_RE = re.compile(r"\A[a-zA-Z_][a-zA-Z0-9._-]{0,63}\Z")
_WAKE_PROFILE_RE = re.compile(r"\Amuse-wake-[a-z0-9-]+\Z")
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_SYSTEMD_UNIT_RE = re.compile(r"\A[A-Za-z0-9@._:-]+\Z")
_ALLOWED_SYSTEM_SYMLINKS = frozenset({Path("/var"), Path("/var/run"), Path("/var/lock"), Path("/tmp")})

InputFn = Callable[[str], str]
SecretFn = Callable[[str], str]
OutputFn = Callable[[str], None]
PreflightFn = Callable[..., list[Any]]


@dataclass(frozen=True)
class WizardResult:
    channels: str
    written_files: tuple[Path, ...] = ()
    tg_config_path: Path | None = None
    wechat_config_path: Path | None = None
    tg_unit_path: Path | None = None
    wechat_unit_path: Path | None = None
    preflight_exit_code: int | None = None
    preflight_items: tuple[Any, ...] = field(default_factory=tuple)


def validate_account_identifier(raw: object, field_name: str = "account") -> str:
    """Validate an account identifier matching TG and WeChat config loaders."""
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a non-empty string")
    value = raw.strip()
    if not value or value != raw:
        raise ValueError(f"{field_name} must be non-empty without leading or trailing whitespace")
    if (
        len(value) > 128
        or value.startswith(".")
        or ".." in value
        or any(ch in value for ch in ("/", "\\", "\x00", ":"))
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise ValueError(f"{field_name} is not path-safe: {value!r}")
    return value


def validate_posix_group(raw: str | None, field_name: str = "shared_group") -> str | None:
    """Validate an optional POSIX group name (rejecting whitespace, control chars, slashes)."""
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a valid POSIX group name")
    if (
        any(ch in raw for ch in ("\r", "\n", "\x00"))
        or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw)
        or not _POSIX_GROUP_RE.fullmatch(raw)
    ):
        raise ValueError(f"{field_name} must be a valid POSIX group name")
    return raw


def _resolve_effective_shared_group(shared_group: str | None, *, dual_channel: bool) -> str | None:
    """Resolve effective shared group: None defaults to muse-bridge only when dual_channel=True."""
    if shared_group is None:
        return DEFAULT_SHARED_GROUP if dual_channel else None
    if shared_group == "":
        return None
    return validate_posix_group(shared_group, "shared_group")


def validate_unit_value(raw: object, field_name: str) -> str:
    """Reject control characters (including CR, LF, NUL) before systemd unit interpolation."""
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a string")
    if not raw or not raw.strip():
        raise ValueError(f"{field_name} must be non-empty")
    if any(ch in raw for ch in ("\r", "\n", "\x00")) or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f"{field_name} contains forbidden control characters")
    return raw


def validate_absolute_path(raw: object, field_name: str) -> str:
    """Validate a non-empty absolute filesystem path without control characters."""
    value = validate_unit_value(raw, field_name).strip()
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{field_name} must be an absolute path: {value!r}")
    return str(path)


def validate_systemd_unit_name(raw: object, field_name: str = "systemd_unit") -> str:
    """Validate a systemd unit name such as ``musegadget@demo.service``."""
    value = validate_unit_value(raw, field_name).strip()
    if not _SYSTEMD_UNIT_RE.fullmatch(value):
        raise ValueError(f"{field_name} is not a valid systemd unit name: {value!r}")
    return value


def validate_web_wake_binding(
    profile: str | None,
    vm_sha256: str | None,
) -> tuple[str | None, str]:
    """Require web_wake_profile and web_wake_vm_sha256 strictly as a valid pair or both absent."""
    prof = (profile or "").strip() or None
    sha = (vm_sha256 or "").strip()
    if prof is None and not sha:
        return None, ""
    if prof is None or not sha:
        raise ValueError(
            "web_wake_profile and web_wake_vm_sha256 must be provided together as a pair"
        )
    if not _WAKE_PROFILE_RE.fullmatch(prof):
        raise ValueError("web_wake_profile must match ^muse-wake-[a-z0-9-]+$")
    if not _SHA256_RE.fullmatch(sha):
        raise ValueError("web_wake_vm_sha256 must be a 64-character lowercase hex SHA-256")
    return prof, sha


def parse_int_csv(raw: str, field_name: str) -> list[int]:
    """Parse a comma-separated list of integers (deduplicated, preserving order)."""
    if not raw or not raw.strip():
        return []
    result: list[int] = []
    seen: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            num = int(token)
        except ValueError as exc:
            raise ValueError(f"{field_name} must contain comma-separated integers") from exc
        if num not in seen:
            seen.add(num)
            result.append(num)
    return result


def parse_str_csv(raw: str, field_name: str = "allowed_user_ids") -> list[str]:
    """Parse a comma-separated list of non-empty strings (deduplicated, preserving order)."""
    if not raw or not raw.strip():
        return []
    result: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if len(token) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
            raise ValueError(f"{field_name} contains an invalid identifier")
        if token not in seen:
            seen.add(token)
            result.append(token)
    return result


def _systemd_quote_token(value: str, field_name: str) -> str:
    """Format a validated path/token for space-separated systemd directives."""
    clean = validate_unit_value(value, field_name)
    if '"' in clean or "\\" in clean:
        raise ValueError(f"{field_name} must not contain quotes or backslashes")
    if any(ch.isspace() for ch in clean):
        return f'"{clean}"'
    return clean


def build_tg_config(
    *,
    account_name: str,
    bot_token: str,
    allowed_user_ids: Sequence[int],
    allowed_chat_ids: Sequence[int] = (),
    socket_path: str | None = None,
    systemd_unit: str | None = None,
    turn_db: str = DEFAULT_TURN_DB,
    state_file: str = DEFAULT_TG_STATE_FILE,
    inbox_dir: str = DEFAULT_TG_INBOX_DIR,
    use_side_chat: bool | None = None,
    notify_native_approvals: bool = False,
    enable_native_approvals: bool = False,
    enable_browser_screenshots: bool = False,
    enable_live_browser_preview: bool = False,
    allow_legacy_text_approvals: bool = False,
    enable_voice_entry: bool = False,
    web_wake_profile: str | None = None,
    web_wake_vm_sha256: str = "",
    web_wake_admin_id: int | None = None,
    web_control_python: str | None = None,
    keep_awake: bool | str = False,
) -> dict[str, Any]:
    """Build a schema-valid Telegram gateway config dict preserving fail-closed defaults."""
    if not isinstance(keep_awake, bool) and keep_awake != "daemon":
        raise ValueError("keep_awake must be a boolean or 'daemon'")
    acct = validate_account_identifier(account_name, "account")
    token = str(bot_token or "").strip()
    if not token or any(ch in token for ch in ("\r", "\n", "\x00")):
        raise ValueError("Telegram bot_token is required and must not contain control characters")

    users = [int(uid) for uid in allowed_user_ids]
    chats = [int(cid) for cid in allowed_chat_ids]
    if not users:
        raise ValueError("At least one numeric Telegram allowed_user_ids entry is required (fail-closed)")

    eff_socket = validate_absolute_path(
        socket_path or f"/run/musegadget-{acct}/musegadget.sock",
        "socket_path",
    )
    eff_unit = validate_systemd_unit_name(
        systemd_unit or f"musegadget@{acct}.service",
        "systemd_unit",
    )
    eff_turn_db = validate_absolute_path(turn_db, "turn_db")
    eff_state_file = validate_absolute_path(state_file, "state_file")
    eff_inbox_dir = validate_absolute_path(inbox_dir, "inbox_dir")

    profile, sha = validate_web_wake_binding(web_wake_profile, web_wake_vm_sha256)
    if web_wake_admin_id is not None:
        if int(web_wake_admin_id) not in users or int(web_wake_admin_id) <= 0:
            raise ValueError("web_wake_admin_id must be a positive ID in allowed_user_ids")

    eff_use_side_chat = bool(chats) if use_side_chat is None else bool(use_side_chat)

    cfg: dict[str, Any] = {
        "allowed_user_ids": users,
        "allowed_chat_ids": chats,
        "turn_db": eff_turn_db,
        "state_file": eff_state_file,
        "inbox_dir": eff_inbox_dir,
        "inbox_max_bytes": 20971520,
        "inbox_retention_sec": 86400,
        "allow_legacy_text_approvals": bool(allow_legacy_text_approvals),
        "notify_native_approvals": bool(notify_native_approvals),
        "enable_native_approvals": bool(enable_native_approvals),
        "enable_browser_screenshots": bool(enable_browser_screenshots),
        "enable_live_browser_preview": bool(enable_live_browser_preview),
        "enable_voice_entry": bool(enable_voice_entry),
        "hooks": {
            "on_record_script": "",
        },
        "defaults": {
            "idle_timeout_sec": 600,
            "keep_awake": keep_awake,
            "wake_timeout_sec": 600,
            "reply_timeout_sec": 300,
            "use_side_chat": eff_use_side_chat,
            "notify_on_wake": True,
            "parse_mode": "HTML",
            "ambient_max": 30,
            "ambient_window_sec": 86400,
            "allow_legacy_text_approvals": bool(allow_legacy_text_approvals),
        },
        "accounts": [
            {
                "name": acct,
                "bot_token": token,
                "socket_path": eff_socket,
                "systemd_unit": eff_unit,
                "use_side_chat": eff_use_side_chat,
                "web_wake_cookie_file": None,
                "web_wake_profile": profile,
                "web_wake_vm_sha256": sha,
                "web_wake_admin_id": int(web_wake_admin_id) if web_wake_admin_id is not None else None,
                "web_wake_after_sec": 15,
                "notify_native_approvals": bool(notify_native_approvals),
                "enable_native_approvals": bool(enable_native_approvals),
                "enable_browser_screenshots": bool(enable_browser_screenshots),
                "enable_live_browser_preview": bool(enable_live_browser_preview),
            }
        ],
    }
    if web_control_python:
        cfg["web_control_python"] = validate_absolute_path(web_control_python, "web_control_python")
    return cfg


def build_wechat_config(
    *,
    wechat_account_name: str,
    muse_account_name: str,
    socket_path: str | None = None,
    systemd_unit: str | None = None,
    allowed_user_ids: Sequence[str] = (),
    turn_db: str = DEFAULT_TURN_DB,
    state_file: str = DEFAULT_WECHAT_STATE_FILE,
    credential_dir: str = DEFAULT_WECHAT_CREDENTIAL_DIR,
    inbox_dir: str = DEFAULT_WECHAT_INBOX_DIR,
    allow_fake_ip_dns: bool = False,
    notify_native_approvals: bool = False,
    enable_native_approvals: bool = False,
    enable_browser_screenshots: bool = False,
    web_wake_profile: str | None = None,
    web_wake_vm_sha256: str = "",
    web_control_python: str | None = None,
) -> dict[str, Any]:
    """Build a schema-valid WeChat iLink config dict preserving fail-closed defaults."""
    wx_acct = validate_account_identifier(wechat_account_name, "wechat_account")
    muse_acct = validate_account_identifier(muse_account_name, "account")
    eff_socket = validate_absolute_path(
        socket_path or f"/run/musegadget-{muse_acct}/musegadget.sock",
        "socket_path",
    )
    eff_unit = validate_systemd_unit_name(
        systemd_unit or f"musegadget@{muse_acct}.service",
        "systemd_unit",
    )
    eff_turn_db = validate_absolute_path(turn_db, "turn_db")
    eff_state_file = validate_absolute_path(state_file, "state_file")
    eff_cred_dir = validate_absolute_path(credential_dir, "credential_dir")
    eff_inbox_dir = validate_absolute_path(inbox_dir, "inbox_dir")
    profile, sha = validate_web_wake_binding(web_wake_profile, web_wake_vm_sha256)

    clean_users = [str(u).strip() for u in allowed_user_ids if str(u).strip()]
    if any(len(u) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in u) for u in clean_users):
        raise ValueError("wechat allowed_user_ids contains an invalid entry")

    cfg: dict[str, Any] = {
        "turn_db": eff_turn_db,
        "state_file": eff_state_file,
        "credential_dir": eff_cred_dir,
        "inbox_dir": eff_inbox_dir,
        "inbox_max_bytes": 20971520,
        "inbox_retention_sec": 86400,
        "ilink_api_base": "https://ilinkai.weixin.qq.com",
        "allow_fake_ip_dns": bool(allow_fake_ip_dns),
        "long_poll_timeout_sec": 35,
        "burst_window_sec": 3,
        "notify_native_approvals": bool(notify_native_approvals),
        "enable_native_approvals": bool(enable_native_approvals),
        "enable_browser_screenshots": bool(enable_browser_screenshots),
        "accounts": [
            {
                "name": wx_acct,
                "muse_account": muse_acct,
                "socket_path": eff_socket,
                "systemd_unit": eff_unit,
                "allowed_user_ids": clean_users,
                "use_side_chat": True,
                "notify_on_wake": True,
                "idle_timeout_sec": 600,
                "wake_timeout_sec": 600,
                "web_wake_cookie_file": None,
                "web_wake_profile": profile,
                "web_wake_vm_sha256": sha,
                "web_wake_after_sec": 15,
                "notify_native_approvals": bool(notify_native_approvals),
                "enable_native_approvals": bool(enable_native_approvals),
                "enable_browser_screenshots": bool(enable_browser_screenshots),
            }
        ],
    }
    if web_control_python:
        cfg["web_control_python"] = validate_absolute_path(web_control_python, "web_control_python")
    return cfg


def render_tg_systemd_unit(
    *,
    install_dir: str = DEFAULT_INSTALL_DIR,
    config_path: str = DEFAULT_TG_CONFIG,
    python_bin: str = DEFAULT_TG_PYTHON,
    shared_group: str | None = None,
    dual_channel: bool = True,
) -> str:
    """Render ``tg-muse-gateway.service`` with shared group & UMask=0007 when configured."""
    inst = validate_absolute_path(install_dir, "install_dir")
    cfg = validate_absolute_path(config_path, "tg_config")
    py = validate_absolute_path(python_bin, "tg_python")
    effective_group = _resolve_effective_shared_group(shared_group, dual_channel=dual_channel)

    script = f"{inst.rstrip('/')}/gadget-gateway/tg_muse_ondemand_gateway.py"
    exec_line = (
        f"{_systemd_quote_token(py, 'tg_python')} "
        f"{_systemd_quote_token(script, 'install_dir')} "
        f"--config {_systemd_quote_token(cfg, 'tg_config')}"
    )

    lines = [
        "[Unit]",
        "Description=On-demand Multi-Account Telegram Gateway for Meta Muse Gadget SDK",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        "ProtectSystem=full",
        "ProtectKernelTunables=true",
        "ProtectKernelModules=true",
        "ProtectControlGroups=true",
    ]
    if effective_group:
        lines.extend(
            [
                f"Group={effective_group}",
                "UMask=0007",
            ]
        )
    else:
        lines.append("UMask=0077")
    lines.extend(
        [
            f"WorkingDirectory={inst}",
            f"ExecStart={exec_line}",
            "Restart=always",
            "RestartSec=5",
            "Environment=PYTHONUNBUFFERED=1",
            "",
            "[Install]",
            "WantedBy=multi-user.target",
            "",
        ]
    )
    return "\n".join(lines)


def _compute_wechat_rw_paths(
    *,
    turn_db: str,
    state_file: str,
    credential_dir: str,
    inbox_dir: str,
    web_wake_profile: str | None = None,
    web_control_enabled: bool = False,
) -> list[str]:
    """Derive deduplicated ReadWritePaths entries dynamically from configured WeChat paths."""
    raw_candidates = [
        Path(validate_absolute_path(turn_db, "turn_db")).parent,
        Path(validate_absolute_path(state_file, "state_file")).parent,
        Path(validate_absolute_path(credential_dir, "credential_dir")),
        Path(validate_absolute_path(inbox_dir, "inbox_dir")),
    ]
    if web_control_enabled and web_wake_profile:
        prof = str(web_wake_profile).strip()
        if not _WAKE_PROFILE_RE.fullmatch(prof):
            raise ValueError("web_wake_profile must match ^muse-wake-[a-z0-9-]+$")
        raw_candidates.append(Path("/var/lib") / prof)
    selected: list[Path] = []
    for candidate in raw_candidates:
        if any(candidate == existing or existing in candidate.parents for existing in selected):
            continue
        selected.append(candidate)
    return [str(p) for p in selected]


def render_wechat_systemd_unit(
    *,
    install_dir: str = DEFAULT_INSTALL_DIR,
    config_path: str = DEFAULT_WECHAT_CONFIG,
    python_bin: str = DEFAULT_WECHAT_PYTHON,
    turn_db: str = DEFAULT_TURN_DB,
    state_file: str = DEFAULT_WECHAT_STATE_FILE,
    credential_dir: str = DEFAULT_WECHAT_CREDENTIAL_DIR,
    inbox_dir: str = DEFAULT_WECHAT_INBOX_DIR,
    shared_group: str | None = None,
    dual_channel: bool = True,
    web_control_enabled: bool = False,
    web_wake_profile: str | None = None,
) -> str:
    """Render ``wechat-muse-bridge.service`` for SDK-only or Web-Control mode."""
    inst = validate_absolute_path(install_dir, "install_dir")
    cfg = validate_absolute_path(config_path, "wechat_config")
    py = validate_absolute_path(python_bin, "wechat_python")
    effective_group = _resolve_effective_shared_group(shared_group, dual_channel=dual_channel)

    rw_paths = _compute_wechat_rw_paths(
        turn_db=turn_db,
        state_file=state_file,
        credential_dir=credential_dir,
        inbox_dir=inbox_dir,
        web_wake_profile=web_wake_profile,
        web_control_enabled=web_control_enabled,
    )
    rw_line = " ".join(_systemd_quote_token(p, "ReadWritePaths") for p in rw_paths)

    script = f"{inst.rstrip('/')}/wechat-bridge/service.py"
    exec_line = (
        f"{_systemd_quote_token(py, 'wechat_python')} "
        f"{_systemd_quote_token(script, 'install_dir')} "
        f"--config {_systemd_quote_token(cfg, 'wechat_config')}"
    )
    umask = "0007" if effective_group else "0077"

    use_default_state_dirs = (
        Path(state_file).parent == Path("/var/lib/wechat-muse-bridge")
        and Path(inbox_dir) == Path("/var/lib/wechat-muse-inbox")
    )

    lines = [
        "[Unit]",
        "Description=WeChat Muse Bridge (iLink channel)",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
    ]
    if web_control_enabled:
        lines.extend(
            [
                "# Web Wake / Web Control enabled: supervisor runs with root privileges solely to",
                "# drop into isolated muse-wake-* worker users via runuser/setuid.",
                "# Non-root user and no-setuid sandbox directives are intentionally omitted here;",
                "# keep config and credential files strictly 0600.",
            ]
        )
    else:
        lines.extend(
            [
                "# SDK-only mode: hardened non-root service isolation.",
                "User=wechat-muse",
                "Group=wechat-muse",
            ]
        )

    if effective_group:
        lines.append(f"SupplementaryGroups={effective_group}")

    lines.extend(
        [
            f"WorkingDirectory={inst}",
            f"ExecStart={exec_line}",
            "Restart=always",
            "RestartSec=5",
            "Environment=PYTHONUNBUFFERED=1",
            "Environment=PYTHONDONTWRITEBYTECODE=1",
            f"UMask={umask}",
        ]
    )
    if use_default_state_dirs:
        lines.extend(
            [
                "StateDirectory=wechat-muse-bridge wechat-muse-inbox",
                "StateDirectoryMode=0700",
            ]
        )
    if not web_control_enabled:
        lines.append("NoNewPrivileges=true")
    lines.extend(
        [
            "PrivateTmp=true",
            "ProtectSystem=strict",
        ]
    )
    if not web_control_enabled:
        lines.append("ProtectHome=true")
    lines.extend(
        [
            f"ReadWritePaths={rw_line}",
            "ProtectKernelTunables=true",
            "ProtectKernelModules=true",
            "ProtectControlGroups=true",
            "PrivateDevices=true",
        ]
    )
    if not web_control_enabled:
        lines.extend(
            [
                "ProtectProc=invisible",
                "ProcSubset=pid",
                "RestrictSUIDSGID=true",
            ]
        )
    lines.extend(
        [
            "RestrictRealtime=true",
            "LockPersonality=true",
            "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        ]
    )
    if not web_control_enabled:
        lines.extend(
            [
                "CapabilityBoundingSet=",
                "AmbientCapabilities=",
            ]
        )
    lines.extend(
        [
            "SystemCallArchitectures=native",
            "MemoryHigh=512M",
            "MemoryMax=1G",
            "TasksMax=512",
            "LimitNOFILE=4096",
            "",
            "[Install]",
            "WantedBy=multi-user.target",
            "",
        ]
    )
    return "\n".join(lines)


def _reject_symlink_ancestors(directory: Path) -> None:
    """Reject any symlink component anywhere in ``directory`` or its ancestors."""
    cur = directory
    while True:
        if cur.is_symlink():
            if cur == directory or cur not in _ALLOWED_SYSTEM_SYMLINKS:
                raise PermissionError(f"Refusing symlink directory in path: {cur}")
        if cur.parent == cur:
            break
        cur = cur.parent


def _mkdir_checked(directory: Path, mode: int) -> None:
    """Create ``directory`` (and missing parents) while refusing symlinked directories."""
    _reject_symlink_ancestors(directory)
    if directory.exists():
        if not directory.is_dir():
            raise NotADirectoryError(f"Parent path is not a directory: {directory}")
        return
    missing: list[Path] = []
    cur = directory
    while not cur.exists() and not cur.is_symlink():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    _reject_symlink_ancestors(cur)
    for part in reversed(missing):
        part.mkdir(mode=mode, exist_ok=True)
        if os.name == "posix":
            os.chmod(part, mode)


def _precheck_destination(path: Path, *, force: bool) -> None:
    """Refuse symlink target/ancestors and existing files (unless force) prior to writing."""
    if path.is_symlink():
        raise PermissionError(f"Refusing to write through symlink target: {path}")
    _reject_symlink_ancestors(path.parent)
    if path.exists() and not force:
        raise FileExistsError(f"Refusing to overwrite existing file without --force: {path}")


def write_atomic_text(
    path: str | Path,
    content: str,
    *,
    mode: int,
    dir_mode: int,
    force: bool = False,
) -> Path:
    """Atomically write UTF-8 text using O_NOFOLLOW sibling temp + fchmod + fsync + replace."""
    target = Path(path)
    parent = target.parent

    _precheck_destination(target, force=force)
    _mkdir_checked(parent, dir_mode)
    _reject_symlink_ancestors(parent)

    tmp_path = parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp_path), flags, mode)
    data = content.encode("utf-8")
    try:
        if os.name == "posix":
            os.fchmod(fd, mode)
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except BaseException:
        try:
            os.close(fd)
        finally:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
        raise
    os.close(fd)

    try:
        if target.is_symlink():
            raise PermissionError(f"Refusing to replace symlink target: {target}")
        _reject_symlink_ancestors(parent)
        os.replace(tmp_path, target)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass
        raise
    return target


def write_private_json(
    path: str | Path,
    payload: dict[str, Any],
    *,
    force: bool = False,
) -> Path:
    """Atomically write a 0600 private JSON file with 0700 parent directory."""
    rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    return write_atomic_text(
        path,
        rendered,
        mode=0o600,
        dir_mode=0o700,
        force=force,
    )


def _prompt_text(input_fn: InputFn, prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    raw = input_fn(f"{prompt}{suffix}: ")
    value = raw.strip() if isinstance(raw, str) else ""
    return value if value else default


def _prompt_bool(input_fn: InputFn, prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    raw = input_fn(f"{prompt} [{hint}]: ")
    value = raw.strip().lower() if isinstance(raw, str) else ""
    if not value:
        return default
    if value in ("y", "yes", "1", "true"):
        return True
    if value in ("n", "no", "0", "false"):
        return False
    raise ValueError(f"Expected yes/no response for {prompt!r}")


def _resolve_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _run_muse_doctor_preflight(
    *,
    tg_config: Path | None,
    wechat_config: Path | None,
    wechat_service_unit: Path | None,
    wechat_python: str | Path | None = None,
) -> tuple[int, list[Any]]:
    repo_root = _resolve_repo_root()
    gw_dir = repo_root / "gadget-gateway"
    if str(gw_dir) not in sys.path:
        sys.path.insert(0, str(gw_dir))
    import muse_doctor  # type: ignore[import-not-found]

    kwargs: dict[str, Any] = {
        "tg_config": tg_config,
        "wechat_config": wechat_config,
        "wechat_service_unit": wechat_service_unit,
    }
    if wechat_python is not None:
        kwargs["wechat_python"] = str(wechat_python)
    items = muse_doctor.run_preflight(**kwargs)
    code = muse_doctor._overall_exit_code(items)
    return code, items


def _read_secret_for_tg(
    args: argparse.Namespace,
    *,
    secret_fn: SecretFn,
    stdin_stream: Any = None,
) -> str:
    if args.bot_token_stdin:
        stream = stdin_stream if stdin_stream is not None else sys.stdin
        raw = stream.readline()
        token = raw.strip() if isinstance(raw, str) else ""
        if not token:
            raise ValueError("No Telegram bot token received on stdin")
        return token

    if args.bot_token_env:
        env_name = args.bot_token_env.strip()
        token = os.environ.get(env_name, "").strip()
        if not token:
            raise ValueError(f"Environment variable {env_name!r} is unset or empty")
        return token

    if args.non_interactive:
        token = os.environ.get(DEFAULT_BOT_TOKEN_ENV, "").strip()
        if not token:
            raise ValueError(
                f"Non-interactive Telegram setup requires --bot-token-env, --bot-token-stdin, "
                f"or {DEFAULT_BOT_TOKEN_ENV} in environment"
            )
        return token

    env_default = os.environ.get(DEFAULT_BOT_TOKEN_ENV, "").strip()
    prompt = "Telegram Bot Token (input hidden)"
    if env_default:
        prompt += f" [Enter to use ${DEFAULT_BOT_TOKEN_ENV}]"
    entered = secret_fn(f"{prompt}: ")
    token = (entered or "").strip() or env_default
    if not token:
        raise ValueError("Telegram bot token is required")
    return token


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="setup.py",
        allow_abbrev=False,
        description=(
            "Interactive & non-interactive onboarding wizard for Telegram & WeChat Muse Bridge. "
            "Generates 0600 configs and 0644 systemd units with fail-closed defaults."
        ),
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Run without interactive prompts using explicit flags and env/stdin secrets.",
    )
    parser.add_argument(
        "--channels",
        choices=("telegram", "wechat", "both"),
        default=None,
        help="Channels to configure: telegram, wechat, or both (default: both).",
    )
    parser.add_argument("--account", default=None, help="Muse account identifier (path-safe).")
    parser.add_argument(
        "--wechat-account",
        default=None,
        help="WeChat account name (default: <account>-wechat).",
    )
    parser.add_argument(
        "--tg-user-ids",
        default=None,
        help="Comma-separated numeric Telegram owner user IDs (required when Telegram enabled).",
    )
    parser.add_argument(
        "--tg-chat-ids",
        default=None,
        help="Optional comma-separated Telegram group chat IDs (enables use_side_chat=true).",
    )
    parser.add_argument(
        "--wechat-user-ids",
        default=None,
        help="Optional comma-separated WeChat allowed_user_ids.",
    )
    parser.add_argument(
        "--allow-fake-ip-dns",
        action="store_true",
        default=False,
        help="Allow fake-IP DNS range (e.g. 198.18.0.0/15) for WeChat iLink.",
    )
    secret_group = parser.add_mutually_exclusive_group()
    secret_group.add_argument(
        "--bot-token-env",
        default=None,
        help=f"Environment variable name containing the Telegram bot token (default in non-interactive: {DEFAULT_BOT_TOKEN_ENV}).",
    )
    secret_group.add_argument(
        "--bot-token-stdin",
        action="store_true",
        default=False,
        help="Read the Telegram bot token from a single line on stdin (never passed via CLI argv).",
    )
    parser.add_argument("--socket-path", default=None, help="Muse gadget Unix socket path.")
    parser.add_argument("--muse-unit", default=None, help="Muse gadget systemd unit name.")
    parser.add_argument("--install-dir", default=DEFAULT_INSTALL_DIR, help="Bridge installation directory.")
    parser.add_argument("--tg-config", default=DEFAULT_TG_CONFIG, help="Output path for Telegram config.json.")
    parser.add_argument("--wechat-config", default=DEFAULT_WECHAT_CONFIG, help="Output path for WeChat config.json.")
    parser.add_argument("--turn-db", default=DEFAULT_TURN_DB, help="Shared SQLite WAL ledger path.")
    parser.add_argument("--tg-state-file", default=DEFAULT_TG_STATE_FILE, help="Telegram state.json path.")
    parser.add_argument("--tg-inbox-dir", default=DEFAULT_TG_INBOX_DIR, help="Telegram inbox directory.")
    parser.add_argument("--wechat-state-file", default=DEFAULT_WECHAT_STATE_FILE, help="WeChat state.json path.")
    parser.add_argument(
        "--wechat-credential-dir",
        default=DEFAULT_WECHAT_CREDENTIAL_DIR,
        help="WeChat credential directory.",
    )
    parser.add_argument("--wechat-inbox-dir", default=DEFAULT_WECHAT_INBOX_DIR, help="WeChat inbox directory.")
    parser.add_argument(
        "--shared-group",
        default=None,
        help=(
            "Shared POSIX group for dual-channel SQLite WAL access "
            "(default: muse-bridge for --channels both, disabled for single-channel; pass '' to disable)."
        ),
    )
    parser.add_argument("--tg-python", default=DEFAULT_TG_PYTHON, help="Python executable for Telegram service.")
    parser.add_argument("--wechat-python", default=DEFAULT_WECHAT_PYTHON, help="Python executable for WeChat service.")
    parser.add_argument("--systemd-dir", default=DEFAULT_SYSTEMD_DIR, help="Directory for generated systemd units.")
    parser.add_argument("--no-systemd", action="store_true", default=False, help="Skip generating systemd unit files.")
    parser.add_argument(
        "--enable-native-approvals",
        action="store_true",
        default=False,
        help="Opt in to interactive native Muse approvals (default: disabled / fail-closed).",
    )
    parser.add_argument(
        "--enable-browser-screenshots",
        action="store_true",
        default=False,
        help="Opt in to /screen cloud browser screenshots (default: disabled / fail-closed).",
    )
    parser.add_argument(
        "--enable-live-browser-preview",
        action="store_true",
        default=False,
        help="Opt in to /watch live browser preview (default: disabled / fail-closed).",
    )
    parser.add_argument(
        "--keep-awake",
        action="store_true",
        default=False,
        help="Always-on mode: keep the Muse connection prewarmed and never idle-sleep (default: on-demand).",
    )
    parser.add_argument(
        "--web-wake-profile",
        default=None,
        help="Optional isolated Web Wake Linux user profile (muse-wake-<name>); requires --web-wake-vm-sha256.",
    )
    parser.add_argument(
        "--web-wake-vm-sha256",
        default="",
        help="64-hex sha256(vm_id) bound to --web-wake-profile.",
    )
    preflight_group = parser.add_mutually_exclusive_group()
    preflight_group.add_argument(
        "--skip-preflight",
        action="store_true",
        default=False,
        help="Skip running muse_doctor.py preflight after writing files.",
    )
    preflight_group.add_argument(
        "--run-preflight",
        action="store_true",
        default=False,
        help="Explicitly run muse_doctor.py preflight after writing files.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Overwrite existing config or systemd unit files.",
    )
    return parser


def run_wizard(
    argv: Sequence[str] | None = None,
    *,
    input_fn: InputFn = input,
    secret_fn: SecretFn = getpass.getpass,
    output_fn: OutputFn = print,
    stdin_stream: Any = None,
    preflight_fn: PreflightFn | None = None,
) -> WizardResult:
    """Execute the onboarding wizard interactively or non-interactively."""
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else [])
    interactive = not args.non_interactive

    if interactive:
        output_fn("=== Telegram & WeChat Muse Bridge Onboarding Wizard ===")
        channels = _prompt_text(
            input_fn,
            "Deployment channels (telegram / wechat / both)",
            args.channels or "both",
        ).lower()
        if channels not in ("telegram", "wechat", "both"):
            raise ValueError("channels must be one of: telegram, wechat, both")

        account = validate_account_identifier(
            _prompt_text(input_fn, "Muse account name", args.account or "demo-muse"),
            "account",
        )
        socket_path = validate_absolute_path(
            _prompt_text(
                input_fn,
                "Muse gadget socket path",
                args.socket_path or f"/run/musegadget-{account}/musegadget.sock",
            ),
            "socket_path",
        )
        muse_unit = validate_systemd_unit_name(
            _prompt_text(
                input_fn,
                "Muse gadget systemd unit",
                args.muse_unit or f"musegadget@{account}.service",
            ),
            "systemd_unit",
        )

        use_tg = channels in ("telegram", "both")
        use_wx = channels in ("wechat", "both")
        dual_channel = channels == "both"

        tg_users: list[int] = []
        tg_chats: list[int] = []
        bot_token = ""
        use_side_chat: bool | None = None
        if use_tg:
            raw_users = _prompt_text(
                input_fn,
                "Telegram allowed_user_ids (comma-separated numeric owner IDs)",
                args.tg_user_ids or "",
            )
            tg_users = parse_int_csv(raw_users, "tg_user_ids")
            if not tg_users:
                raise ValueError("At least one numeric Telegram user ID is required")
            raw_chats = _prompt_text(
                input_fn,
                "Telegram allowed_chat_ids for group chats (optional, comma-separated)",
                args.tg_chat_ids or "",
            )
            tg_chats = parse_int_csv(raw_chats, "tg_chat_ids")
            if tg_chats:
                use_side_chat = _prompt_bool(
                    input_fn,
                    "Group chats configured — enable use_side_chat to isolate group sessions from main chat?",
                    default=True,
                )
            bot_token = _read_secret_for_tg(args, secret_fn=secret_fn, stdin_stream=stdin_stream)

        wechat_account = args.wechat_account or f"{account}-wechat"
        wx_users: list[str] = []
        allow_fake_ip_dns = args.allow_fake_ip_dns
        if use_wx:
            wechat_account = validate_account_identifier(
                _prompt_text(input_fn, "WeChat account name", wechat_account),
                "wechat_account",
            )
            raw_wx_users = _prompt_text(
                input_fn,
                "WeChat allowed_user_ids (optional, comma-separated; empty = owner-only after QR login)",
                args.wechat_user_ids or "",
            )
            wx_users = parse_str_csv(raw_wx_users, "wechat_user_ids")
            allow_fake_ip_dns = _prompt_bool(
                input_fn,
                "Allow fake-IP DNS range (198.18.0.0/15, only if behind transparent proxy)?",
                default=args.allow_fake_ip_dns,
            )

        enable_native_approvals = _prompt_bool(
            input_fn,
            "Opt in to native Muse approvals (/approvals)? (fail-closed default: No)",
            default=args.enable_native_approvals,
        )
        enable_browser_screenshots = _prompt_bool(
            input_fn,
            "Opt in to cloud browser screenshots (/screen)? (fail-closed default: No)",
            default=args.enable_browser_screenshots,
        )
        enable_live_browser_preview = False
        if use_tg:
            enable_live_browser_preview = _prompt_bool(
                input_fn,
                "Opt in to live cloud browser preview (/watch)? (fail-closed default: No)",
                default=args.enable_live_browser_preview,
            )

        web_wake_profile = args.web_wake_profile
        web_wake_vm_sha256 = args.web_wake_vm_sha256
        if (
            enable_native_approvals
            or enable_browser_screenshots
            or enable_live_browser_preview
            or web_wake_profile
            or web_wake_vm_sha256
        ):
            web_wake_profile = (
                _prompt_text(
                    input_fn,
                    "Optional Web Wake Linux profile (muse-wake-<name>, blank to skip)",
                    web_wake_profile or "",
                )
                or None
            )
            if web_wake_profile:
                web_wake_vm_sha256 = _prompt_text(
                    input_fn,
                    "Bound sha256(vm_id) (64 lowercase hex chars)",
                    web_wake_vm_sha256 or "",
                )
        web_wake_profile, web_wake_vm_sha256 = validate_web_wake_binding(
            web_wake_profile, web_wake_vm_sha256
        )

        default_group = (
            args.shared_group
            if args.shared_group is not None
            else (DEFAULT_SHARED_GROUP if dual_channel else "")
        )
        shared_group = _resolve_effective_shared_group(
            _prompt_text(input_fn, "Shared POSIX group for SQLite WAL access (blank to disable)", default_group),
            dual_channel=dual_channel,
        )
        turn_db = validate_absolute_path(
            _prompt_text(input_fn, "Shared SQLite WAL ledger path (turn_db)", args.turn_db),
            "turn_db",
        )
        tg_config_path = (
            Path(validate_absolute_path(_prompt_text(input_fn, "Telegram config.json path", args.tg_config), "tg_config"))
            if use_tg
            else None
        )
        wechat_config_path = (
            Path(validate_absolute_path(_prompt_text(input_fn, "WeChat config.json path", args.wechat_config), "wechat_config"))
            if use_wx
            else None
        )
        gen_systemd = not args.no_systemd and _prompt_bool(
            input_fn,
            "Generate systemd service unit file(s)?",
            default=True,
        )
        systemd_dir = (
            Path(validate_absolute_path(_prompt_text(input_fn, "systemd unit output directory", args.systemd_dir), "systemd_dir"))
            if gen_systemd
            else None
        )
        should_preflight = (
            True
            if args.run_preflight
            else (False if args.skip_preflight else _prompt_bool(input_fn, "Run muse_doctor.py preflight now?", default=True))
        )
        force = args.force
    else:
        channels = args.channels or "both"
        use_tg = channels in ("telegram", "both")
        use_wx = channels in ("wechat", "both")
        dual_channel = channels == "both"

        if not args.account:
            raise ValueError("--account is required in --non-interactive mode")
        account = validate_account_identifier(args.account, "account")
        socket_path = validate_absolute_path(
            args.socket_path or f"/run/musegadget-{account}/musegadget.sock",
            "socket_path",
        )
        muse_unit = validate_systemd_unit_name(
            args.muse_unit or f"musegadget@{account}.service",
            "systemd_unit",
        )
        tg_users = parse_int_csv(args.tg_user_ids or "", "tg_user_ids") if use_tg else []
        tg_chats = parse_int_csv(args.tg_chat_ids or "", "tg_chat_ids") if use_tg else []
        if use_tg and not tg_users:
            raise ValueError("--tg-user-ids is required when Telegram is enabled")
        use_side_chat = True if tg_chats else False
        bot_token = _read_secret_for_tg(args, secret_fn=secret_fn, stdin_stream=stdin_stream) if use_tg else ""

        wechat_account = validate_account_identifier(
            args.wechat_account or f"{account}-wechat",
            "wechat_account",
        )
        wx_users = parse_str_csv(args.wechat_user_ids or "", "wechat_user_ids")
        allow_fake_ip_dns = bool(args.allow_fake_ip_dns)
        enable_native_approvals = bool(args.enable_native_approvals)
        enable_browser_screenshots = bool(args.enable_browser_screenshots)
        enable_live_browser_preview = bool(args.enable_live_browser_preview)
        web_wake_profile, web_wake_vm_sha256 = validate_web_wake_binding(
            args.web_wake_profile, args.web_wake_vm_sha256
        )
        shared_group = _resolve_effective_shared_group(args.shared_group, dual_channel=dual_channel)
        turn_db = validate_absolute_path(args.turn_db, "turn_db")
        tg_config_path = Path(validate_absolute_path(args.tg_config, "tg_config")) if use_tg else None
        wechat_config_path = Path(validate_absolute_path(args.wechat_config, "wechat_config")) if use_wx else None
        gen_systemd = not args.no_systemd
        systemd_dir = Path(validate_absolute_path(args.systemd_dir, "systemd_dir")) if gen_systemd else None
        should_preflight = not args.skip_preflight
        force = bool(args.force)

    written: list[Path] = []
    tg_unit_path: Path | None = None
    wechat_unit_path: Path | None = None
    unit_shared_group_arg = shared_group if shared_group is not None else ""

    planned_json_writes: list[tuple[Path, dict[str, Any], str]] = []
    planned_text_writes: list[tuple[Path, str, str]] = []

    if use_tg and tg_config_path is not None:
        tg_cfg = build_tg_config(
            account_name=account,
            bot_token=bot_token,
            allowed_user_ids=tg_users,
            allowed_chat_ids=tg_chats,
            socket_path=socket_path,
            systemd_unit=muse_unit,
            turn_db=turn_db,
            state_file=args.tg_state_file,
            inbox_dir=args.tg_inbox_dir,
            use_side_chat=use_side_chat,
            notify_native_approvals=False,
            enable_native_approvals=enable_native_approvals,
            enable_browser_screenshots=enable_browser_screenshots,
            enable_live_browser_preview=enable_live_browser_preview,
            allow_legacy_text_approvals=False,
            enable_voice_entry=False,
            web_wake_profile=web_wake_profile,
            web_wake_vm_sha256=web_wake_vm_sha256,
            keep_awake=bool(getattr(args, "keep_awake", False)),
        )
        planned_json_writes.append((tg_config_path, tg_cfg, f"[OK] Wrote Telegram config (0600): {tg_config_path}"))

    if use_wx and wechat_config_path is not None:
        wx_cfg = build_wechat_config(
            wechat_account_name=wechat_account,
            muse_account_name=account,
            socket_path=socket_path,
            systemd_unit=muse_unit,
            allowed_user_ids=wx_users,
            turn_db=turn_db,
            state_file=args.wechat_state_file,
            credential_dir=args.wechat_credential_dir,
            inbox_dir=args.wechat_inbox_dir,
            allow_fake_ip_dns=allow_fake_ip_dns,
            notify_native_approvals=False,
            enable_native_approvals=enable_native_approvals,
            enable_browser_screenshots=enable_browser_screenshots,
            web_wake_profile=web_wake_profile,
            web_wake_vm_sha256=web_wake_vm_sha256,
        )
        planned_json_writes.append((wechat_config_path, wx_cfg, f"[OK] Wrote WeChat config (0600): {wechat_config_path}"))

    if gen_systemd and systemd_dir is not None:
        if use_tg and tg_config_path is not None:
            tg_unit = render_tg_systemd_unit(
                install_dir=args.install_dir,
                config_path=str(tg_config_path),
                python_bin=args.tg_python,
                shared_group=unit_shared_group_arg,
                dual_channel=dual_channel,
            )
            tg_unit_path = systemd_dir / "tg-muse-gateway.service"
            planned_text_writes.append((tg_unit_path, tg_unit, f"[OK] Wrote Telegram systemd unit (0644): {tg_unit_path}"))

        if use_wx and wechat_config_path is not None:
            wx_web_control = bool(
                web_wake_profile
                or enable_native_approvals
                or enable_browser_screenshots
                or bool(wx_cfg.get("enable_cloud_media_forwarding"))
                or any(
                    bool(acct.get("enable_cloud_media_forwarding"))
                    for acct in wx_cfg.get("accounts", [])
                    if isinstance(acct, dict)
                )
            )
            wx_unit = render_wechat_systemd_unit(
                install_dir=args.install_dir,
                config_path=str(wechat_config_path),
                python_bin=args.wechat_python,
                turn_db=turn_db,
                state_file=args.wechat_state_file,
                credential_dir=args.wechat_credential_dir,
                inbox_dir=args.wechat_inbox_dir,
                shared_group=unit_shared_group_arg,
                dual_channel=dual_channel,
                web_control_enabled=wx_web_control,
                web_wake_profile=web_wake_profile,
            )
            wechat_unit_path = systemd_dir / "wechat-muse-bridge.service"
            planned_text_writes.append((wechat_unit_path, wx_unit, f"[OK] Wrote WeChat systemd unit (0644): {wechat_unit_path}"))

    # Pre-check every planned destination before writing anything to prevent partial writes on conflict.
    for dest, _, _ in planned_json_writes:
        _precheck_destination(dest, force=force)
    for dest, _, _ in planned_text_writes:
        _precheck_destination(dest, force=force)

    for dest, payload, msg in planned_json_writes:
        written.append(write_private_json(dest, payload, force=force))
        output_fn(msg)
    for dest, text, msg in planned_text_writes:
        written.append(write_atomic_text(dest, text, mode=0o644, dir_mode=0o755, force=force))
        output_fn(msg)

    preflight_code: int | None = None
    preflight_items: list[Any] = []
    if should_preflight:
        if preflight_fn is not None:
            preflight_items = list(
                preflight_fn(
                    tg_config=tg_config_path,
                    wechat_config=wechat_config_path,
                    wechat_service_unit=wechat_unit_path,
                )
            )
            sev = {"ok": 0, "skip": 0, "warn": 1, "crit": 2}
            preflight_code = max((sev.get(getattr(i, "status", "crit"), 2) for i in preflight_items), default=0)
        else:
            preflight_code, preflight_items = _run_muse_doctor_preflight(
                tg_config=tg_config_path,
                wechat_config=wechat_config_path,
                wechat_service_unit=wechat_unit_path,
                wechat_python=args.wechat_python if use_wx else None,
            )
        output_fn(f"[PREFLIGHT] Completed with exit code {preflight_code} ({len(preflight_items)} checks)")
        for item in preflight_items:
            status = str(getattr(item, "status", "?")).upper()
            name = str(getattr(item, "name", "unknown"))
            detail = str(getattr(item, "detail", ""))
            output_fn(f"  [{status}] {name}: {detail}")

    return WizardResult(
        channels=channels,
        written_files=tuple(written),
        tg_config_path=tg_config_path,
        wechat_config_path=wechat_config_path,
        tg_unit_path=tg_unit_path,
        wechat_unit_path=wechat_unit_path,
        preflight_exit_code=preflight_code,
        preflight_items=tuple(preflight_items),
    )


def main(argv: Sequence[str] | None = None) -> int:
    try:
        result = run_wizard(argv)
    except KeyboardInterrupt:
        print("\nSetup aborted by user.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"Setup error: {exc}", file=sys.stderr)
        return 1
    if result.preflight_exit_code == 2:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
